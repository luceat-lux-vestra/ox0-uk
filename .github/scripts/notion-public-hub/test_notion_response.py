import unittest
from copy import deepcopy
from dataclasses import replace
from uuid import UUID

import hub_projection as h
import notion_response as n


def uid(i):
    return str(UUID(int=i))


def target(project=False):
    schema = h.PROJECT_SCHEMA if project else h.PUBLICATION_SCHEMA
    return {"landing_id":uid(1),"database_id":uid(2),"source_id":uid(3),
            "schema":schema.copy(),"properties":{k:("title" if v=="title" else f"p%{i:02X}")
                       for i,(k,v) in enumerate(schema.items())}}


def options(t):
    schema=t["schema"]
    values={}
    for k,typ in schema.items():
        if typ not in {"select","multi_select"}:
            continue
        choices=(h.PROJECT_KINDS if schema==h.PROJECT_SCHEMA else
                 h.SOURCES if k=="Source" else h.PUBLICATION_KINDS if k=="Kind"
                 else {"alpha","beta"})
        values[k]={f"{k}-{i}":{"id":f"{k}-{i}","name":v,"color":"default"}
                   for i,v in enumerate(sorted(choices))}
    return values


def plain(text):
    return {"type":"text","text":{"content":text,"link":None},"annotations":n.DEFAULT_ANNOTATIONS.copy(),
            "plain_text":text,"href":None}


def fixture(project=False):
    t=target(project); opts=options(t); props=t["properties"]; schema=t["schema"]
    fields=({"Name":"fixture","Repository":f"https://github.com/{h.OWNER}/fixture",
             "Kind":"Original","Language":"Rust"} if project else
            {"Title":"Public article","Source":"Blog","Kind":"Article","Published":"2026-12-23T13:00:00.100000Z",
             "Revised":None,"Language":"en","Canonical URL":"https://blog.ox0.uk/fixture-post",
             "Topics":["alpha","beta"]})
    byname={k:{v["name"]:v["id"] for v in y.values()} for k,y in opts.items()}
    expected=h.row_payload(fields,t,byname)
    raw_props={}
    pages={}
    for k,typ in schema.items():
        ident=props[k]; v=expected[ident][typ]
        if typ in n.TEXT_TYPES:
            fragments=[plain(x["text"]["content"]) for x in v]
            raw_value=fragments
            page_results=[{"object":"property_item","id":ident,"type":typ,typ:x} for x in fragments]
            pages[ident]=(n.PropertyPage(None,{"object":"list","type":"property_item",
                "property_item":{"id":ident,"type":typ,typ:{},"next_url":None},
                "results":page_results,"has_more":False,"next_cursor":None}),)
        elif typ=="select":
            raw_value=deepcopy(opts[k][v["id"]])
        elif typ=="multi_select":
            raw_value=[deepcopy(opts[k][x["id"]]) for x in reversed(v)]
        elif typ=="date":
            raw_value=None if v is None else {"start":v["start"],"end":None,"time_zone":None}
        else:
            raw_value=v
        raw_props[k]={"id":ident,"type":typ,typ:raw_value}
    raw={"object":"page","id":uid(9),"parent":{"type":"data_source_id",
        "data_source_id":t["source_id"],"database_id":t["database_id"]},
        "public_url":None,"is_archived":False,"in_trash":False,"properties":raw_props,
        "created_by":{"object":"user","id":uid(20)},"created_time":"2026-12-23T13:01:00.000Z"}
    children=(n.PropertyPage(None,{"object":"list","type":"block","block":{},"results":[],
                                  "has_more":False,"next_cursor":None}),)
    return raw,t,opts,pages,children,expected


class ResponseTests(unittest.TestCase):
    def normalize(self, fixture_, **kw):
        raw,t,opts,pages,children,expected=fixture_
        args={"expected_page_id":raw["id"],"property_pages":pages,"children_pages":children,
              "require_complete_properties":True,"require_empty_children":True}
        args.update(kw)
        return n.normalize_page(raw,t,opts,**args)

    def test_documented_project_and_publication_shape(self):
        for project in (False,True):
            f=fixture(project)
            page=self.normalize(f)
            self.assertTrue(n.assert_matches(page,f[-1]))
            self.assertEqual(page.properties,f[-1])
            self.assertTrue(page.complete_properties_verified)
            self.assertTrue(page.children_empty_verified)
            self.assertNotIn("created_by",repr(page))

    def test_response_parent_exact_source_and_database(self):
        for changes in ({"data_source_id":uid(30)},{"database_id":uid(31)},{"type":"database_id"}):
            f=fixture()
            f[0]["parent"].update(changes)
            with self.subTest(changes=changes),self.assertRaises(h.Blocked):
                self.normalize(f)
        f=fixture();f[0]["parent"].pop("database_id")
        with self.assertRaises(h.Blocked):self.normalize(f)

    def test_public_url_is_observation_not_sharing_assertion(self):
        f=fixture();f[0]["public_url"]="https://example.notion.site/fixture"
        page=self.normalize(f)
        self.assertEqual(page.public_url,"https://example.notion.site/fixture")
        with self.assertRaises(h.Blocked):n.assert_matches(page,f[-1])
        self.assertTrue(n.assert_matches(page,f[-1],require_private=False))
        f[0]["public_url"]=None;f[0]["is_archived"]=True
        with self.assertRaises(h.Blocked):n.assert_matches(self.normalize(f),f[-1])
        f[0]["is_archived"]=False;f[0].pop("in_trash")
        with self.assertRaises(h.Blocked):self.normalize(f)

    def test_missing_extra_wrong_id_type_property_blocks(self):
        for mode in ("missing","extra","id","type"):
            f=fixture()
            values=f[0]["properties"]
            if mode=="missing":values.pop("Language")
            elif mode=="extra":values["Private"]={"id":"hidden","type":"rich_text","rich_text":[]}
            elif mode=="id":values["Language"]["id"]="other"
            else:values["Language"]["type"]="title"
            with self.subTest(mode=mode),self.assertRaises(h.Blocked):self.normalize(f)

    def test_plain_text_multipage_fragments_normalize(self):
        f=fixture();ident=f[1]["properties"]["Title"]
        title=[plain("Public "),plain("article")]
        f[0]["properties"]["Title"]["title"]=title
        def part(cursor,next_cursor,fragment):
            return n.PropertyPage(cursor,{"object":"list","type":"property_item",
                "property_item":{"id":ident,"type":"title","title":{},"next_url":
                    "https://example.test/never-follow" if next_cursor else None},
                "results":[{"object":"property_item","id":ident,"type":"title","title":fragment}],
                "has_more":next_cursor is not None,"next_cursor":next_cursor})
        f[3][ident]=(part(None,"opaque cursor",title[0]),part("opaque cursor",None,title[1]))
        self.assertTrue(n.assert_matches(self.normalize(f),f[-1]))

    def test_rich_text_format_links_mentions_and_plain_text_conflict(self):
        for field,value in (("href","https://example.test"),("type","mention"),("plain_text","drift")):
            f=fixture();f[0]["properties"]["Title"]["title"][0][field]=value
            with self.subTest(field=field),self.assertRaises(h.Blocked):self.normalize(f)
        f=fixture();f[0]["properties"]["Title"]["title"][0]["annotations"]["bold"]=True
        with self.assertRaises(h.Blocked):self.normalize(f)
        f=fixture();f[0]["properties"]["Title"]["title"][0]["text"]["link"]={"url":"https://example.test"}
        with self.assertRaises(h.Blocked):self.normalize(f)

    def test_property_list_missing_wrong_cursor_or_identity_and_conflict(self):
        for mode in ("missing","cursor","id","type","incomplete","conflict"):
            f=fixture();pid=f[1]["properties"]["Title"];page=f[3][pid][0]
            if mode=="missing":f[3].pop(pid)
            elif mode=="cursor":f[3][pid]=(replace(page,cursor="opaque"),)
            elif mode=="id":page.response["property_item"]["id"]="other"
            elif mode=="type":page.response["results"][0]["type"]="rich_text"
            elif mode=="incomplete":page.response["request_status"]={"type":"incomplete"}
            else:page.response["results"][0]["title"]=plain("wrong")
            with self.subTest(mode=mode),self.assertRaises(h.Blocked):self.normalize(f)

    def test_incomplete_optional_proof_never_matches_default(self):
        f=fixture()
        page=self.normalize(f,property_pages=None,children_pages=None,
            require_complete_properties=False,require_empty_children=False)
        with self.assertRaises(h.Blocked):n.assert_matches(page,f[-1])
        self.assertTrue(n.assert_matches(page,f[-1],require_complete_properties=False,
                                         require_empty_children=False))

    def test_page_content_metadata_is_not_adopted(self):
        for key in ("icon","cover","custom_page"):
            f=fixture();f[0][key]={"private_fixture":"not metadata-only"}
            with self.subTest(key=key),self.assertRaises(h.Blocked):self.normalize(f)
        f=fixture();f[0]["properties"]["Title"]["title"][0]["annotations"]["bold"]=0
        with self.assertRaises(h.Blocked):self.normalize(f)

    def test_children_nonempty_or_incomplete(self):
        f=fixture()
        f[4][0].response["results"].append({"object":"block","id":uid(50),"type":"paragraph",
                                            "paragraph":{"rich_text":[plain("PRIVATE BODY")]}})
        with self.assertRaises(h.Blocked):self.normalize(f)
        page=self.normalize(f,require_empty_children=False)
        self.assertNotIn("PRIVATE BODY",repr(page))
        with self.assertRaises(h.Blocked):n.assert_matches(page,f[-1])
        f=fixture();f[4][0].response["has_more"]=True;f[4][0].response["next_cursor"]="next"
        with self.assertRaises(h.Blocked):self.normalize(f)

    def test_option_name_color_id_and_duplicate_multiselect(self):
        for key,value in (("id","unknown"),("name","Other"),("color","red")):
            f=fixture();f[0]["properties"]["Source"]["select"][key]=value
            with self.subTest(key=key),self.assertRaises(h.Blocked):self.normalize(f)
        f=fixture();v=f[0]["properties"]["Topics"]["multi_select"];v.append(deepcopy(v[0]))
        with self.assertRaises(h.Blocked):self.normalize(f)

    def test_utc_fractional_dates_and_null_fields(self):
        f=fixture();f[0]["properties"]["Published"]["date"]["start"]="2026-12-23T22:00:00.1+09:00"
        self.assertTrue(n.assert_matches(self.normalize(f),f[-1]))
        for field,value in (("end","2026-12-24"),("time_zone","Asia/Seoul")):
            f=fixture();f[0]["properties"]["Published"]["date"][field]=value
            with self.subTest(field=field),self.assertRaises(h.Blocked):self.normalize(f)
        f=fixture();f[0]["properties"]["Published"]["date"]["start"]="2026-12-23T13:00:00.9Z"
        with self.assertRaises(h.Blocked):n.assert_matches(self.normalize(f),f[-1])

    def test_url_canonical_source_host_and_repository_scope(self):
        for value in ("https://evil.example.test/fixture-post","https://blog.ox0.uk/fixture-post/",
                      "https://blog.ox0.uk/%66ixture-post","http://blog.ox0.uk/fixture-post"):
            f=fixture();f[0]["properties"]["Canonical URL"]["url"]=value
            with self.subTest(value=value),self.assertRaises(h.Blocked):self.normalize(f)
        f=fixture(True);f[0]["properties"]["Repository"]["url"]="https://github.com/other/repo"
        with self.assertRaises(h.Blocked):self.normalize(f)

    def test_source_options_and_wrong_target_schema(self):
        f=fixture();raw,t,options_,*_=f
        source={"object":"data_source","id":t["source_id"],"in_trash":False,
                "parent":{"type":"database_id","database_id":t["database_id"]},"properties":{}}
        for k,typ in t["schema"].items():
            source["properties"][k]={"id":t["properties"][k],"name":k,"type":typ}
            if k in options_:
                source["properties"][k][typ]={"options":list(options_[k].values())}
        self.assertEqual(n.options_from_source(t,source),options_)
        source["properties"]["Topics"]["multi_select"]["options"].append(
            source["properties"]["Topics"]["multi_select"]["options"][0])
        with self.assertRaises(h.Blocked):n.options_from_source(t,source)
        t["properties"]["Language"]=t["properties"]["Title"]
        with self.assertRaises(h.Blocked):self.normalize(f)


if __name__=="__main__":
    unittest.main()
