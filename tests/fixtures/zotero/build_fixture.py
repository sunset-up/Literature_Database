import sqlite3
from pathlib import Path


def build_zotero_db(path: Path) -> Path:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE items (
            itemID INTEGER PRIMARY KEY,
            itemTypeID INTEGER NOT NULL,
            key TEXT NOT NULL,
            dateModified TEXT NOT NULL
        );
        CREATE TABLE itemTypes (itemTypeID INTEGER PRIMARY KEY, typeName TEXT NOT NULL);
        CREATE TABLE fields (fieldID INTEGER PRIMARY KEY, fieldName TEXT NOT NULL);
        CREATE TABLE itemDataValues (valueID INTEGER PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE itemData (itemID INTEGER, fieldID INTEGER, valueID INTEGER);
        CREATE TABLE creators (
            creatorID INTEGER PRIMARY KEY,
            firstName TEXT,
            lastName TEXT,
            fieldMode INTEGER NOT NULL
        );
        CREATE TABLE creatorTypes (
            creatorTypeID INTEGER PRIMARY KEY,
            creatorType TEXT NOT NULL
        );
        CREATE TABLE itemCreators (
            itemID INTEGER,
            creatorID INTEGER,
            creatorTypeID INTEGER,
            orderIndex INTEGER
        );
        CREATE TABLE itemAttachments (
            itemID INTEGER PRIMARY KEY,
            parentItemID INTEGER,
            linkMode INTEGER NOT NULL,
            contentType TEXT,
            path TEXT
        );
        CREATE TABLE collections (
            collectionID INTEGER PRIMARY KEY,
            parentCollectionID INTEGER,
            collectionName TEXT NOT NULL,
            key TEXT NOT NULL
        );
        CREATE TABLE collectionItems (collectionID INTEGER, itemID INTEGER);
        """
    )
    connection.executemany(
        "INSERT INTO itemTypes VALUES (?, ?)",
        [(1, "journalArticle"), (2, "attachment")],
    )
    connection.executemany(
        "INSERT INTO items VALUES (?, ?, ?, ?)",
        [
            (1, 1, "ABCD2345", "2026-07-10 10:00:00"),
            (2, 1, "EFGH6789", "2026-07-10 10:00:00"),
            (3, 2, "PDF23456", "2026-07-10 10:01:00"),
            (4, 2, "LINK2345", "2026-07-10 10:02:00"),
            (5, 2, "PDF23457", "2026-07-10 10:03:00"),
        ],
    )
    connection.executemany(
        "INSERT INTO fields VALUES (?, ?)",
        [(1, "title"), (2, "date"), (3, "publicationTitle"), (4, "DOI")],
    )
    connection.executemany(
        "INSERT INTO itemDataValues VALUES (?, ?)",
        [
            (1, "A 中文 Study #1"),
            (2, "A Second Study"),
            (3, "Publisher Full Text"),
            (4, "Linked Full Text"),
            (5, "Supplementary Material"),
            (6, "2024-05-01"),
            (7, "2025"),
            (8, "Journal: 数据 Science"),
            (9, " 10.1234/example.2024.001 "),
        ],
    )
    connection.executemany(
        "INSERT INTO itemData VALUES (?, ?, ?)",
        [
            (1, 1, 1),
            (1, 2, 6),
            (1, 3, 8),
            (1, 4, 9),
            (2, 1, 2),
            (2, 2, 7),
            (3, 1, 3),
            (4, 1, 4),
            (5, 1, 5),
        ],
    )
    connection.executemany(
        "INSERT INTO creators VALUES (?, ?, ?, ?)",
        [
            (1, "Ada", "Lovelace", 0),
            (2, "", "OpenAI Research", 1),
        ],
    )
    connection.execute("INSERT INTO creatorTypes VALUES (?, ?)", (1, "author"))
    connection.executemany(
        "INSERT INTO itemCreators VALUES (?, ?, ?, ?)",
        [(1, 1, 1, 0), (1, 2, 1, 1)],
    )
    connection.executemany(
        "INSERT INTO itemAttachments VALUES (?, ?, ?, ?, ?)",
        [
            (3, 1, 0, "application/pdf", "storage:paper #1?.pdf"),
            (4, 2, 2, "application/pdf", "C:/linked/linked-paper.pdf"),
            (5, 1, 0, "application/pdf", "storage:supplement.pdf"),
        ],
    )
    connection.executemany(
        "INSERT INTO collections VALUES (?, ?, ?, ?)",
        [(1, None, "Research", "CLL23456"), (2, 1, "子集合", "SUBC2345")],
    )
    connection.executemany(
        "INSERT INTO collectionItems VALUES (?, ?)",
        [(1, 1), (2, 1), (2, 2)],
    )
    connection.commit()
    connection.close()
    return path
