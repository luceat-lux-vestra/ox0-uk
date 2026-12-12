"""Independent synthetic publication policies for offline regression tests."""


def publication_sources():
    """Fresh fixture catalogue; deployed source inclusion is not a test prerequisite."""
    return [
        {"name": "Knowledge", "host": "ek.ox0.uk", "path": "/index.xml",
         "date_authority": "page_or_feed_order", "allowed_languages": ["en", "ko"],
         "url_authority": "canonical_or_og_sitemap", "sitemap_path": "/sitemap.xml"},
        {"name": "Research", "host": "r2a.ox0.uk", "path": "/index.xml",
         "date_authority": "page_or_feed_order", "allowed_languages": ["en", "ko"],
         "url_authority": "canonical_or_og_sitemap", "sitemap_path": "/sitemap.xml"},
        {"name": "Writing", "host": "blog.ox0.uk", "path": "/rss/",
         "date_authority": "feed", "allowed_languages": ["en"],
         "url_authority": "canonical",
         "locale_catalogue": {"repo": "fixture-blog", "id": 1001, "directory": "posts",
                              "manifest": "article.json", "max_entries": 2}},
    ]
