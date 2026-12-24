import unittest

from seed_plan import Blocked
from public_evidence import (
    MAX_HEAD_BYTES, MAX_PER_SOURCE, SITEMAP_NS, canonical, classify_sitemap,
    parse_blog_feeds, parse_blog_head, parse_blog_rss, parse_quartz_head, parse_sitemap,
)

BLOG_KO = "https://blog.ox0.uk/hello-ko"
BLOG_EN = "https://blog.ox0.uk/hello-en"
EK = "https://ek.ox0.uk/concepts/consensus"
R2A = "https://r2a.ox0.uk/experiments/sample"
GUID = "ab01" * 6
NS = SITEMAP_NS[1:-1]


def sitemap(*urls, index=False):
    root, entry = ("sitemapindex", "sitemap") if index else ("urlset", "url")
    return f'<{root} xmlns="{NS}" xmlns:i="https://example.test/images">' + "".join(
        f"<{entry}><loc>{u}</loc><i:image><i:loc>https://unrelated.example.test/image</i:loc></i:image></{entry}>"
        for u in urls
    ) + f"</{root}>"


def feed(link, guid=GUID, *, permalink="false", title="Hello &amp; welcome", date="Wed, 23 Dec 2026 14:00:00 GMT"):
    return ('<rss version="2.0"><channel><title>Feed</title><item>'
            f'<title>{title}</title><link>{link}</link><guid isPermaLink="{permalink}">{guid}</guid>'
            f'<pubDate>{date}</pubDate><description>PRIVATE-LIKE BODY MUST NOT BE OUTPUT</description>'
            '</item></channel></rss>')


def head(url=EK, title="Consensus", lang="en", published="2026-12-23T14:00:00Z",
         revised="2026-12-23T15:00:00Z", extra="", body="PRIVATE-LIKE BODY"):
    return (f'<!doctype html><html lang="{lang}"><head><title>{title}</title>'
            f'<link rel="canonical" href="{url}"><meta property="og:title" content="{title}">'
            f'<meta property="og:url" content="{url}">'
            f'<meta property="article:published_time" content="{published}">'
            f'<meta property="article:modified_time" content="{revised}">{extra}'
            f'</head><body>{body}</body></html>')


class SitemapTests(unittest.TestCase):
    def test_direct_namespace_only(self):
        self.assertEqual(parse_sitemap("Blog", sitemap(BLOG_KO, BLOG_EN)), (BLOG_KO, BLOG_EN))
        self.assertEqual(parse_sitemap("Blog", sitemap("https://blog.ox0.uk/sitemap-posts.xml", index=True), index=True),
                         ("https://blog.ox0.uk/sitemap-posts.xml",))

    def test_xml_utf8_declaration_agrees_with_localized_metadata(self):
        url="https://ek.ox0.uk/concepts/café"
        expected=("https://ek.ox0.uk/concepts/caf%C3%A9",)
        for declaration in ("", '<?xml version="1.0"?>',
                            '<?xml version="1.0" encoding="UTF-8"?>',
                            "<?xml version='1.0' encoding = 'utf-8' standalone='yes'?>"):
            with self.subTest(declaration=declaration):
                raw=declaration+sitemap(url)
                self.assertEqual(parse_sitemap("EK",raw.encode("utf-8")),expected)
                self.assertEqual(parse_sitemap("EK",raw),expected)
                self.assertEqual(parse_sitemap("EK",raw.encode("utf-8-sig")),expected)
        for encoding in ("ISO-8859-1","windows-1252","UTF-16","US-ASCII"):
            declaration=f'<?xml version="1.0" encoding="{encoding}"?>'
            with self.subTest(encoding=encoding),self.assertRaisesRegex(Blocked,"non-UTF-8 public XML declaration"):
                parse_sitemap("EK",(declaration+sitemap(url)).encode("utf-8"))
            with self.assertRaisesRegex(Blocked,"non-UTF-8 public XML declaration"):
                parse_blog_rss((declaration+feed(BLOG_KO,title="Café")).encode("utf-8"),"ko",[BLOG_KO])
        for prefix in ("", '<?xml version="1.0" encoding="UTF-8"?>'):
            rss=(prefix+feed(BLOG_KO,title="Café")).encode("utf-8")
            self.assertEqual(parse_blog_rss(rss,"ko",[BLOG_KO])[0].title,"Café")
    def test_xml_rejects_nul_and_unsupported_byte_order(self):
        raw=sitemap(EK)
        for encoding in ("utf-16-le","utf-16-be"):
            with self.subTest(encoding=encoding),self.assertRaises(Blocked):
                parse_sitemap("EK",raw.encode(encoding))
        with self.assertRaises(Blocked):
            parse_sitemap("EK",raw.replace("</loc>","\x00</loc>"))
        self.assertEqual(parse_sitemap("EK",raw.encode("utf-8-sig")),(EK,))
    def test_dtd_and_entity_declarations_block(self):
        for raw in ('<!DOCTYPE urlset [<!ENTITY x "bad">]>' + sitemap(EK),
                    '<!ENTITY x "bad">' + sitemap(EK), sitemap(EK).encode("utf-16")):
            with self.subTest(raw=repr(raw)[:60]), self.assertRaises(Blocked):
                parse_sitemap("EK", raw)

    def test_wrong_namespace_duplicate_loc_and_foreign_host(self):
        for raw in (
            sitemap(EK).replace(NS, "https://wrong.example.test"),
            sitemap(EK).replace("</loc>", "</loc><loc>" + EK + "</loc>", 1),
            sitemap("https://other.example.test/concepts/consensus"),
            sitemap(EK, EK + "/"),
        ):
            with self.subTest(raw=raw[:100]), self.assertRaises(Blocked):
                parse_sitemap("EK", raw)

    def test_index_and_caps(self):
        with self.assertRaises(Blocked):
            parse_sitemap("Blog", sitemap("https://blog.ox0.uk/plausible-post", index=True), index=True)
        with self.assertRaises(Blocked):
            parse_sitemap("Blog", sitemap(BLOG_KO), index=True)
        with self.assertRaises(Blocked):
            parse_sitemap("EK", sitemap(*(f"https://ek.ox0.uk/concepts/{i}" for i in range(MAX_PER_SOURCE + 1))))

    def test_url_variants(self):
        for url in ('http://ek.ox0.uk/concepts/consensus',
                    'https://ek.ox0.uk:443/concepts/a', 'https://x@ek.ox0.uk/concepts/a',
                    'https://ek.ox0.uk/concepts/a?x=1', 'https://ek.ox0.uk/concepts/a#x',
                    'https://ek.ox0.uk/concepts/%2E%2E/a', 'https://ek.ox0.uk/concepts/a%2Fb',
                    'https://ek.ox0.uk/concepts//a', 'https://ek.ox0.uk/concepts/a%00'):
            with self.subTest(url=url), self.assertRaises(Blocked):
                canonical("EK", url)

    def test_shared_canonical_path_contract_and_bounds(self):
        import hub_projection as hp
        from public_url_contract import MAX_PUBLIC_URL
        host="ek.ox0.uk"
        prefix=f"https://{host}/concepts/"
        self.assertEqual(canonical("EK",f"https://{host}/",root=True),f"https://{host}/")
        for suffix in ("ordinary~name-1", "문서%20name", "name!$&'()*+,;=:@/"):
            with self.subTest(suffix=suffix):
                source=canonical("EK",prefix+suffix)
                self.assertEqual(canonical("EK",source),source)
                self.assertEqual(hp.canonical_public_url(prefix+suffix,{host}),source)
                self.assertEqual(hp.canonical_public_url(source,{host}),source)
        for invalid in ("name[1]", "name{1}"):
            with self.subTest(invalid=invalid), self.assertRaises(Blocked):
                canonical("EK",prefix+invalid)
            with self.subTest(invalid=invalid), self.assertRaises(hp.Blocked):
                hp.canonical_public_url(prefix+invalid,{host})
        n, remainder=divmod(MAX_PUBLIC_URL-len(prefix),9)
        literal=prefix+"한"*n+"a"*remainder
        uri=canonical("EK",literal)
        self.assertEqual(len(uri),MAX_PUBLIC_URL)
        self.assertEqual(canonical("EK",uri),uri)
        self.assertEqual(hp.canonical_public_url(literal,{host}),uri)
        self.assertEqual(hp.canonical_public_url(uri,{host}),uri)
        for invalid in (literal+"a",uri+"a"):
            with self.assertRaises(Blocked):
                canonical("EK",invalid)
            with self.assertRaises(hp.Blocked):
                hp.canonical_public_url(invalid,{host})

    def test_unicode_equivalent_paths_cannot_duplicate_rows(self):
        iri = "https://ek.ox0.uk/concepts/한글"
        uri = "https://ek.ox0.uk/concepts/%ED%95%9C%EA%B8%80"
        self.assertEqual(canonical("EK", iri), uri)
        with self.assertRaises(Blocked):
            parse_sitemap("EK", sitemap(iri, uri))

    def test_ek_known_navigation(self):
        urls = ["https://ek.ox0.uk/", "https://ek.ox0.uk/tags/test",
                "https://ek.ox0.uk/categories", "https://ek.ox0.uk/concepts",
                "https://ek.ox0.uk/patterns/README", "https://ek.ox0.uk/systems/index",
                EK, "https://ek.ox0.uk/patterns/factory", "https://ek.ox0.uk/systems/cache"]
        self.assertEqual(classify_sitemap("EK", urls), tuple(urls[-3:]))
        with self.assertRaises(Blocked):
            classify_sitemap("EK", ["https://ek.ox0.uk/unknown/ambiguous"])

    def test_r2a_mandatory_explicit_classification(self):
        urls = ["https://r2a.ox0.uk/", R2A]
        self.assertEqual(classify_sitemap("R2A", urls, r2a_routes={
            "/": "navigation", "/experiments/sample": "article"}), (R2A,))
        for mapping in (None, {"/": "navigation"}, {"/": "article", "/experiments/sample": "article"},
                        {"/": "navigation", "/experiments/sample": "article", "/extra": "navigation"}):
            with self.subTest(mapping=mapping), self.assertRaises(Blocked):
                classify_sitemap("R2A", urls, r2a_routes=mapping)

    def test_blog_rejects_navigation_in_posts_sitemap(self):
        for u in ("https://blog.ox0.uk/", "https://blog.ox0.uk/ko", "https://blog.ox0.uk/ko/rss"):
            with self.subTest(u=u), self.assertRaises(Blocked):
                classify_sitemap("Blog", [u])


class BlogTests(unittest.TestCase):
    def test_feed_exact_metadata_only_and_default_registry(self):
        record, = parse_blog_rss(feed(BLOG_KO), "ko", [BLOG_KO, BLOG_EN])
        self.assertEqual((record.title, record.language, record.published),
                         ("Hello & welcome", "ko", "2026-12-23T14:00:00Z"))
        self.assertEqual(record.revised, "")
        self.assertIsNone(record.native_id)
        self.assertNotIn("PRIVATE-LIKE BODY", repr(record))

    def test_verified_opaque_persistent_id_only(self):
        record, = parse_blog_rss(feed(BLOG_KO), "ko", [BLOG_KO], verified_guids={BLOG_KO: GUID})
        self.assertEqual(record.native_id, GUID)
        for raw, mapping in ((feed(BLOG_KO, permalink="true"), {BLOG_KO: GUID}),
                             (feed(BLOG_KO), {BLOG_KO: "different"}),
                             (feed(BLOG_KO, guid=BLOG_KO), {BLOG_KO: BLOG_KO})):
            with self.subTest(mapping=mapping), self.assertRaises(Blocked):
                parse_blog_rss(raw, "ko", [BLOG_KO], verified_guids=mapping)

    def test_locale_coverage_wrong_url_or_date_and_duplicate_field(self):
        for raw, authority in (
            (feed(BLOG_EN), [BLOG_KO]),
            (feed(BLOG_KO, date="yesterday"), [BLOG_KO]),
            (feed(BLOG_KO).replace("</pubDate>", "</pubDate><pubDate>bad</pubDate>"), [BLOG_KO]),
        ):
            with self.subTest(raw=raw[:90]), self.assertRaises(Blocked):
                parse_blog_rss(raw, "ko", authority)

    def test_both_locale_feeds_require_global_guid_uniqueness(self):
        records = parse_blog_feeds(feed(BLOG_KO), feed(BLOG_EN, guid="cd" * 12), [BLOG_KO, BLOG_EN])
        self.assertEqual(len(records), 2)
        with self.assertRaises(Blocked):
            parse_blog_feeds(feed(BLOG_KO), feed(BLOG_EN), [BLOG_KO, BLOG_EN])
        with self.assertRaises(Blocked):
            parse_blog_feeds(feed(BLOG_KO), feed(BLOG_KO, guid="cd" * 12), [BLOG_KO, BLOG_EN])

    def test_partial_rss_is_only_enrichment_when_explicit(self):
        authority = [BLOG_KO, BLOG_KO + "-older", BLOG_EN]
        with self.assertRaises(Blocked):
            parse_blog_feeds(feed(BLOG_KO), feed(BLOG_EN, guid="cd" * 12), authority, require_complete=True)
        self.assertEqual(len(parse_blog_feeds(
            feed(BLOG_KO), feed(BLOG_EN, guid="cd" * 12), authority,
            require_complete=False)), 2)
        with self.assertRaises(Blocked):
            parse_blog_rss(feed(BLOG_KO), "ko", authority,
                           verified_guids={BLOG_KO + "-older": GUID})

    def test_evidence_to_published_projection_preserves_approved_hosts(self):
        from publication_index import Published
        for record in (parse_blog_head(BLOG_KO,head(url=BLOG_KO,lang="ko")),
                       parse_blog_rss(feed(BLOG_KO),"ko",[BLOG_KO])[0],
                       parse_quartz_head("EK",EK,head()),
                       parse_quartz_head("R2A",R2A,head(url=R2A))):
            with self.subTest(source=record.source):
                value=record.as_published()
                self.assertIsInstance(value,Published)
                fields=value.fields()
                self.assertEqual(fields["Canonical URL"],record.canonical_url)
                self.assertEqual(fields["Source"],record.source)
                self.assertEqual(fields["Title"],record.title)

    def test_blog_head_optional_dates_and_locale(self):
        meta = head(url=BLOG_KO, lang="ko-KR")
        record = parse_blog_head(BLOG_KO, meta)
        self.assertEqual(record.language, "ko-KR")
        self.assertIsNone(record.native_id)
        raw = meta.replace('property="article:published_time"', 'property="other"').replace(
            'property="article:modified_time"', 'property="other"')
        record = parse_blog_head(BLOG_KO, raw)
        self.assertEqual((record.published, record.revised), ("", ""))
        with self.assertRaises(Blocked):
            parse_blog_head(BLOG_KO, head(url=BLOG_KO, lang="fr"))

    def test_duplicate_feed_item(self):
        raw = feed(BLOG_KO)
        body = raw.split("<item>", 1)[1].split("</item>", 1)[0]
        with self.assertRaises(Blocked):
            parse_blog_rss(raw.replace("</channel>", f"<item>{body}</item></channel>"), "ko", [BLOG_KO])


class QuartzTests(unittest.TestCase):
    def test_metadata_only_exact_host_lang_and_dates(self):
        record = parse_quartz_head("EK", EK, head())
        self.assertEqual((record.source, record.title, record.kind, record.language),
                         ("EK", "Consensus", "Knowledge", "en"))
        self.assertEqual(record.published, "2026-12-23T14:00:00Z")
        self.assertEqual(record.revised, "2026-12-23T15:00:00Z")
        self.assertNotIn("PRIVATE-LIKE BODY", repr(record))
        self.assertIsNone(record.native_id)
        self.assertEqual(parse_quartz_head("R2A", R2A, head(url=R2A)).kind, "Research note")

    def test_reject_drift_conflicts_or_missing(self):
        variants = (
            head(url="https://ek.ox0.uk/concepts/different"),
            head(url="https://r2a.ox0.uk/concepts/consensus"),
            head(extra=f'<link rel="canonical" href="{EK}">'),
            head(extra='<meta property="article:published_time" content="2026-12-23T15:30:00Z">'),
            head().replace('property="og:title" content="Consensus"', 'property="og:title" content="Other"'),
            head().replace('property="article:modified_time"', 'property="other"'),
            head(lang=""),
            head(published="2026-12-23"),
            head(published="2026-12-23T15:00:00.50Z", revised="2026-12-23T15:00:00Z"),
            head().replace("</head>", ""),
            "<html><body>" + head() + "</body></html>",
        )
        for raw in variants:
            with self.subTest(raw=raw[:110]), self.assertRaises(Blocked):
                parse_quartz_head("EK", EK, raw)

    def test_body_metadata_is_ignored(self):
        record = parse_quartz_head("EK", EK, head(body='<meta property="og:title" content="WRONG">'))
        self.assertEqual(record.title, "Consensus")
        blog = parse_blog_head(BLOG_KO, head(url=BLOG_KO, lang="ko",
                                            body='<meta property="og:title" content="WRONG">'))
        self.assertEqual(blog.title,"Consensus")

    def test_body_start_with_head_still_open_rejected_even_if_later_closed(self):
        for parse,raw in ((lambda v:parse_quartz_head("EK",EK,v),head()),
                          (lambda v:parse_blog_head(BLOG_KO,v),head(url=BLOG_KO,lang="ko"))):
            malformed=raw.replace("</head><body>","<body>").replace("</body>","</head></body>")
            with self.subTest(raw=malformed[:100]), self.assertRaises(Blocked):
                parse(malformed)

    def test_explicit_head_structure_required(self):
        for raw in (head(extra="<div></div>"), head(extra="stray text"),
                    head(extra="<template></template>"),
                    head(extra="<noscript></noscript>")):
            with self.subTest(raw=raw[:80]), self.assertRaises(Blocked):
                parse_quartz_head("EK", EK, raw)

    def test_well_formed_head_raw_and_void_elements_accepted(self):
        raw=head(extra=('\n<script type="application/json">{"value":"sample"}</script>'
                        '<style>body { color: black; }</style>'
                        '<meta name="description" content="sample" />\n'))
        record=parse_quartz_head("EK",EK,raw)
        self.assertEqual(record.title,"Consensus")

    def test_legacy_script_escape_state_is_unsupported(self):
        for parse,raw in ((lambda v:parse_quartz_head("EK",EK,v),head()),
                          (lambda v:parse_blog_head(BLOG_KO,v),head(url=BLOG_KO,lang="ko"))):
            standard=raw.replace("</head>",'<script>const sample = 1;</script>'
                                         '<style><!-- body { color: black; } --></style></head>')
            self.assertEqual(parse(standard).title,"Consensus")
            unsupported=raw.replace("</head>",'<script><!-- const sample = 1; --></script></head>')
            with self.assertRaises(Blocked):
                parse(unsupported)

    def test_ordinary_comments_and_doctype_preserve_metadata(self):
        for parse,raw in ((lambda v:parse_quartz_head("EK",EK,v),head()),
                          (lambda v:parse_blog_head(BLOG_KO,v),head(url=BLOG_KO,lang="ko"))):
            ordinary=raw.replace("<!doctype html>","<!DOCTYPE HTML >\n<!-- outer note -->\r\n")
            ordinary=ordinary.replace("<head>","<head>\n<!-- normal note\nsecond line -->")
            ordinary=ordinary.replace("</head>","<!-- ordinary -- divider --></head>")
            self.assertEqual(parse(ordinary),parse(raw))

    def test_unsupported_comment_and_declaration_forms_fail_closed(self):
        for parse,raw in ((lambda v:parse_quartz_head("EK",EK,v),head()),
                          (lambda v:parse_blog_head(BLOG_KO,v),head(url=BLOG_KO,lang="ko"))):
            for markup in ("<!--> sample -->","<!-- sample -- >",
                           "<!-- sample --!> note -->","<![CDATA[sample]]>",
                           "<!sample>","<?sample?>","<!DOCTYPE html>",
                           "<![sample]>"):
                with self.subTest(markup=markup),self.assertRaises(Blocked):
                    parse(raw.replace("<head>","<head>"+markup))
            with self.assertRaises(Blocked):
                parse(raw.replace("</head>","</ head>"))
            with self.assertRaises(Blocked):
                parse(raw.replace("Consensus","Consensus<!-- note -->",1))

    def test_html_utf8_declarations_agree_with_localized_metadata(self):
        for url,parse in ((EK,lambda raw:parse_quartz_head("EK",EK,raw)),
                          (BLOG_KO,lambda raw:parse_blog_head(BLOG_KO,raw))):
            for declaration in ("", '<meta charset="UTF-8">', '<meta charset=utf-8 />',
                '<meta http-equiv="Content-Type" content="text/html; charset=UTF-8">',
                """<meta http-equiv=content-type content='text/html; charset="utf-8"'>"""):
                raw=head(url=url,title="Café").replace("<head>","<head>"+declaration)
                with self.subTest(declaration=declaration):
                    self.assertEqual(parse(raw.encode("utf-8")).title,"Café")
                    self.assertEqual(parse(raw.encode("utf-8-sig")).title,"Café")
            for declaration in ('<meta charset="ISO-8859-1">',
                '<meta charset="windows-1252">',
                '<meta http-equiv="content-type" content="text/html; charset=US-ASCII">',
                '<meta http-equiv="content-type" content="text/html; charset=UTF-8; charset=UTF-16">',
                '<meta charset>', '<meta http-equiv="content-type">'):
                raw=head(url=url,title="Café").replace("<head>","<head>"+declaration)
                with self.subTest(declaration=declaration),self.assertRaises(Blocked):
                    parse(raw.encode("utf-8"))
    def test_encoding_declarations_after_head_do_not_change_projection(self):
        for url,parse in ((EK,lambda raw:parse_quartz_head("EK",EK,raw)),
                          (BLOG_KO,lambda raw:parse_blog_head(BLOG_KO,raw))):
            for declaration in ("", '<meta charset="UTF-8">', '<meta charset=utf-8 />',
                                '<meta http-equiv="Content-Type" content="text/html; charset=UTF-8" />'):
                body=declaration+'<meta property="og:title" content="Different">'
                raw=head(url=url,title="Café",body=body).encode("utf-8")
                self.assertEqual(parse(raw).title,"Café")
            for declaration in ('<meta charset="ISO-8859-1">','<meta charset="windows-1252" />',
                                '<meta http-equiv="Content-Type" content="text/html; charset=US-ASCII" />'):
                # A normal separately declared charset must agree with the
                # supported UTF-8 input, regardless of head/body placement.
                for position in ("after-head","body"):
                    raw=head(url=url,title="Café",body=declaration if position=="body" else "")
                    if position=="after-head":
                        raw=raw.replace("</head>","</head>"+declaration)
                    with self.subTest(declaration=declaration,position=position),self.assertRaises(Blocked):
                        parse(raw.encode("utf-8"))
    def test_all_admitted_head_start_tags_require_same_attribute_syntax(self):
        for url,parse in ((EK,lambda raw:parse_quartz_head("EK",EK,raw)),
                          (BLOG_KO,lambda raw:parse_blog_head(BLOG_KO,raw))):
            raw=head(url=url,extra="<script type='text/javascript'>sample</script><style>p { color: blue }</style><base href='/'>")
            self.assertEqual(parse(raw).title,"Consensus")
            for tag in ("head","title","script","style","base"):
                valid=raw.replace(f"<{tag}",f'<{tag} data-note="sample"',1)
                self.assertEqual(parse(valid).title,"Consensus")
                invalid=raw.replace(f"<{tag}",f'<{tag} data-note="first" data-note="second"',1)
                with self.subTest(tag=tag),self.assertRaises(Blocked):
                    parse(invalid)
    def test_metadata_attributes_require_unambiguous_references(self):
        for url,parse in (("https://ek.ox0.uk/concepts/a&topic",lambda u,v:parse_quartz_head("EK",u,v)),
                          ("https://blog.ox0.uk/a&topic",parse_blog_head)):
            raw=head(url=url,title="A&amp;B")
            for entity in ("&amp;","&#38;","&#x26;"):
                html=raw.replace(url,url.replace("&",entity)).replace('rel="canonical"',"rel=canonical")
                record=parse(url,html)
                self.assertEqual(record.canonical_url,url)
                self.assertEqual(record.title,"A&B")
            # Raw ampersands or unknown references are unsupported in
            # evidence values even if a lenient parser returns a string.
            with self.assertRaises(Blocked):parse(url,raw)
            with self.assertRaises(Blocked):
                parse(url,raw.replace(url,url.replace("&","&unknown;")))
            good=raw.replace(url,url.replace("&","&amp;"))
            with self.assertRaises(Blocked):
                parse(url,good.replace('property="og:url"','property="og:url&unknown;"'))
            with self.assertRaises(Blocked):
                parse(url,good.replace('rel="canonical" href=', 'rel="canonical"href='))
            self.assertEqual(parse(url,good.replace('rel="canonical"','rel="alternate \t CANONICAL"')).canonical_url,url)
            with self.assertRaises(Blocked):
                parse(url,good.replace('rel="canonical"','rel="alternate&nbsp;canonical"'))
            for invalid_reference in ("&#xFDD0;","&#65535;","&#x1FFFF;"):
                with self.subTest(reference=invalid_reference),self.assertRaises(Blocked):
                    parse(url,good.replace('content="A&amp;B"',f'content="A{invalid_reference}B"'))

    def test_title_text_uses_exact_same_character_reference_contract(self):
        for url,parse in ((EK,lambda raw:parse_quartz_head("EK",EK,raw)),
                          (BLOG_KO,lambda raw:parse_blog_head(BLOG_KO,raw))):
            def title_only(title):
                raw=head(url=url,title=title)
                return raw.replace(f'<meta property="og:title" content="{title}">',"")
            for literal in ("A&amp;B","A&#38;B","A&#x26;B"):
                with self.subTest(literal=literal):
                    self.assertEqual(parse(title_only(literal)).title,"A&B")
                    self.assertEqual(parse(head(url=url,title=literal)).title,"A&B")
            for invalid in ("A&#xFDD0;B","A&#65535;B","A&#x1FFFF;B",
                            "A&unknown;B","A&amp","A&B","A&#x1F;B"):
                with self.subTest(invalid=invalid),self.assertRaises(Blocked):
                    parse(title_only(invalid))

    def test_timezone_and_fraction_order(self):
        record = parse_quartz_head("EK", EK, head(published="2026-12-23T23:00:00+09:00",
                                                   revised="2026-12-23T14:00:00.1Z"))
        self.assertEqual(record.published, "2026-12-23T14:00:00Z")
        self.assertEqual(record.revised, "2026-12-23T14:00:00.100000Z")

    def test_bounded_head_size(self):
        with self.assertRaises(Blocked):
            parse_quartz_head("EK", EK, head() + "x" * MAX_HEAD_BYTES)


if __name__ == "__main__":
    unittest.main()
