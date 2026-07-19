"""Supported Zotero schema surface and all repository SQL."""

import sqlite3

REQUIRED_SCHEMA: dict[str, frozenset[str]] = {
    "items": frozenset({"itemID", "itemTypeID", "key", "dateModified"}),
    "itemTypes": frozenset({"itemTypeID", "typeName"}),
    "fields": frozenset({"fieldID", "fieldName"}),
    "itemData": frozenset({"itemID", "fieldID", "valueID"}),
    "itemDataValues": frozenset({"valueID", "value"}),
    "creators": frozenset({"creatorID", "firstName", "lastName", "fieldMode"}),
    "itemCreators": frozenset({"itemID", "creatorID", "creatorTypeID", "orderIndex"}),
    "creatorTypes": frozenset({"creatorTypeID", "creatorType"}),
    "itemAttachments": frozenset(
        {"itemID", "parentItemID", "linkMode", "contentType", "path"}
    ),
    "collections": frozenset(
        {"collectionID", "parentCollectionID", "collectionName", "key"}
    ),
    "collectionItems": frozenset({"collectionID", "itemID"}),
}


LIST_ITEMS_SQL = """
WITH item_values AS (
    SELECT
        id.itemID,
        MAX(CASE WHEN f.fieldName = 'title' THEN v.value END) AS title,
        MAX(CASE WHEN f.fieldName = 'date' THEN v.value END) AS item_date
    FROM itemData AS id
    JOIN fields AS f ON f.fieldID = id.fieldID
    JOIN itemDataValues AS v ON v.valueID = id.valueID
    GROUP BY id.itemID
),
creator_values AS (
    SELECT ordered.itemID, group_concat(ordered.display_name, char(31)) AS creators
    FROM (
        SELECT
            ic.itemID,
            CASE
                WHEN c.fieldMode = 1 THEN trim(c.lastName)
                ELSE trim(coalesce(c.firstName, '') || ' ' || coalesce(c.lastName, ''))
            END AS display_name,
            ic.orderIndex
        FROM itemCreators AS ic
        JOIN creators AS c ON c.creatorID = ic.creatorID
        JOIN creatorTypes AS ct ON ct.creatorTypeID = ic.creatorTypeID
        WHERE ct.creatorType = 'author'
        ORDER BY ic.itemID, ic.orderIndex
    ) AS ordered
    GROUP BY ordered.itemID
),
base AS (
    SELECT
        i.itemID,
        i.key AS item_key,
        i.dateModified AS date_modified,
        item_values.title,
        item_values.item_date,
        creator_values.creators,
        EXISTS (
            SELECT 1
            FROM itemAttachments AS ia
            WHERE ia.parentItemID = i.itemID
              AND ia.linkMode IN (0, 1)
              AND (
                  lower(coalesce(ia.contentType, '')) = 'application/pdf'
                  OR lower(coalesce(ia.path, '')) LIKE '%.pdf'
              )
        ) AS has_convertible_pdf
    FROM items AS i
    JOIN itemTypes AS it ON it.itemTypeID = i.itemTypeID
    LEFT JOIN item_values ON item_values.itemID = i.itemID
    LEFT JOIN creator_values ON creator_values.itemID = i.itemID
    WHERE it.typeName != 'attachment'
)
SELECT
    base.item_key,
    base.title,
    base.item_date,
    base.creators,
    base.date_modified,
    base.has_convertible_pdf
FROM base
WHERE (
        :cursor_date IS NULL
        OR base.date_modified < :cursor_date
        OR (base.date_modified = :cursor_date AND base.item_key > :cursor_key)
    )
  AND (:query_pattern IS NULL OR base.title LIKE :query_pattern ESCAPE '\\')
  AND (
        :collection_key IS NULL
        OR EXISTS (
            SELECT 1
            FROM collectionItems AS ci
            JOIN collections AS collection ON collection.collectionID = ci.collectionID
            WHERE ci.itemID = base.itemID AND collection.key = :collection_key
        )
    )
  AND (
        :convertible_filter IS NULL
        OR base.has_convertible_pdf = :convertible_filter
    )
ORDER BY base.date_modified DESC, base.item_key ASC
LIMIT :limit_plus_one
"""


ITEM_EXISTS_SQL = """
SELECT 1
FROM items AS i
JOIN itemTypes AS it ON it.itemTypeID = i.itemTypeID
WHERE i.key = :item_key AND it.typeName != 'attachment'
"""


GET_ITEM_SQL = """
WITH item_values AS (
    SELECT
        id.itemID,
        MAX(CASE WHEN f.fieldName = 'title' THEN v.value END) AS title,
        MAX(CASE WHEN f.fieldName = 'date' THEN v.value END) AS item_date,
        MAX(CASE WHEN f.fieldName = 'publicationTitle' THEN v.value END) AS publication,
        MAX(CASE WHEN f.fieldName = 'DOI' THEN v.value END) AS doi
    FROM itemData AS id
    JOIN fields AS f ON f.fieldID = id.fieldID
    JOIN itemDataValues AS v ON v.valueID = id.valueID
    GROUP BY id.itemID
),
creator_values AS (
    SELECT ordered.itemID, group_concat(ordered.display_name, char(31)) AS creators
    FROM (
        SELECT
            ic.itemID,
            CASE
                WHEN c.fieldMode = 1 THEN trim(c.lastName)
                ELSE trim(coalesce(c.firstName, '') || ' ' || coalesce(c.lastName, ''))
            END AS display_name,
            ic.orderIndex
        FROM itemCreators AS ic
        JOIN creators AS c ON c.creatorID = ic.creatorID
        JOIN creatorTypes AS ct ON ct.creatorTypeID = ic.creatorTypeID
        WHERE ct.creatorType = 'author'
        ORDER BY ic.itemID, ic.orderIndex
    ) AS ordered
    GROUP BY ordered.itemID
)
SELECT
    i.itemID AS item_id,
    i.key AS item_key,
    item_values.title,
    item_values.item_date,
    item_values.publication,
    item_values.doi,
    creator_values.creators
FROM items AS i
JOIN itemTypes AS it ON it.itemTypeID = i.itemTypeID
LEFT JOIN item_values ON item_values.itemID = i.itemID
LEFT JOIN creator_values ON creator_values.itemID = i.itemID
WHERE i.key = :item_key AND it.typeName != 'attachment'
"""


COLLECTIONS_SQL = """
SELECT collectionID, parentCollectionID, collectionName, key
FROM collections
ORDER BY collectionID ASC
"""


COLLECTION_MEMBERSHIPS_SQL = """
SELECT collectionID
FROM collectionItems
WHERE itemID = :item_id
ORDER BY collectionID ASC
"""


ATTACHMENTS_SQL = """
SELECT
    parent.key AS parent_item_key,
    attachment.key AS attachment_item_key,
    title_value.value AS title,
    ia.contentType AS content_type,
    ia.path AS attachment_path,
    ia.linkMode AS link_mode
FROM items AS parent
JOIN itemAttachments AS ia ON ia.parentItemID = parent.itemID
JOIN items AS attachment ON attachment.itemID = ia.itemID
JOIN itemTypes AS attachment_type ON attachment_type.itemTypeID = attachment.itemTypeID
LEFT JOIN fields AS title_field ON title_field.fieldName = 'title'
LEFT JOIN itemData AS title_data
    ON title_data.itemID = attachment.itemID AND title_data.fieldID = title_field.fieldID
LEFT JOIN itemDataValues AS title_value ON title_value.valueID = title_data.valueID
WHERE parent.key = :item_key
  AND attachment_type.typeName = 'attachment'
  AND ia.linkMode IN (0, 1, 2)
  AND (
      lower(coalesce(ia.contentType, '')) = 'application/pdf'
      OR lower(coalesce(ia.path, '')) LIKE '%.pdf'
  )
ORDER BY attachment.key ASC
"""


class ZoteroSchemaMapper:
    """Validate the exact table/column surface used by the read adapter."""

    required_schema = REQUIRED_SCHEMA

    def missing_requirements(self, connection: sqlite3.Connection) -> dict[str, set[str]]:
        rows = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        table_names = {str(row["name"]) for row in rows}
        missing: dict[str, set[str]] = {}
        for table, required_columns in self.required_schema.items():
            if table not in table_names:
                missing[table] = set(required_columns)
                continue
            columns = {
                str(row["name"])
                for row in connection.execute(f'PRAGMA table_info("{table}")')
            }
            absent_columns = set(required_columns) - columns
            if absent_columns:
                missing[table] = absent_columns
        return missing
