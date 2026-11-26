"""在现有试点数据库上增加附件原件、版本和检索记录。"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS attachment_originals (
    sha256 TEXT PRIMARY KEY, data BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS attachment_versions (
    attachment_id TEXT NOT NULL, version INTEGER NOT NULL, parent_url TEXT NOT NULL,
    url TEXT NOT NULL, sha256 TEXT NOT NULL REFERENCES attachment_originals(sha256),
    kind TEXT NOT NULL, acquired_at TEXT NOT NULL, acquisition TEXT NOT NULL,
    visibility TEXT NOT NULL, parse_status TEXT NOT NULL, parse_detail TEXT, body TEXT, title TEXT,
    PRIMARY KEY (attachment_id, version),
    FOREIGN KEY (parent_url, url) REFERENCES attachment_links(parent_url, url)
);
CREATE VIEW IF NOT EXISTS current_attachments AS
    SELECT v.* FROM attachment_versions v
    WHERE v.version = (
        SELECT MAX(p.version) FROM attachment_versions p
        WHERE p.attachment_id = v.attachment_id AND p.body IS NOT NULL
    ) AND v.visibility = (
        SELECT latest.visibility FROM attachment_versions latest
        WHERE latest.attachment_id = v.attachment_id ORDER BY latest.version DESC LIMIT 1
    );
CREATE VIEW IF NOT EXISTS search_records_with_attachments_v2 AS
    SELECT url AS search_key, url, title, published, body, source, parent_url,
           'public' AS visibility, '可读' AS parse_status
    FROM searchable_documents
    WHERE url NOT IN (SELECT url FROM current_attachments)
    UNION ALL
    SELECT a.attachment_id, a.url, COALESCE(a.title,l.name), COALESCE(d.published,''), a.body, j.source,
           a.parent_url, a.visibility, a.parse_status
    FROM current_attachments a JOIN attachment_links l USING(parent_url,url)
    JOIN jobs j ON j.url=a.parent_url LEFT JOIN documents d ON d.url=a.parent_url;
"""
