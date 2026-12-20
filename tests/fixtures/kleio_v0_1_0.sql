-- Frozen SQLite schema and synthetic fixture matching Kleio v0.1.0.
CREATE TABLE IF NOT EXISTS latest (singleton INTEGER PRIMARY KEY CHECK(singleton=1), owner TEXT, stamp TEXT, payload TEXT);
CREATE TABLE IF NOT EXISTS traffic (owner TEXT, repo INTEGER, day TEXT, views INTEGER, visitors INTEGER, clones INTEGER, cloners INTEGER, PRIMARY KEY(owner,repo,day));
CREATE TABLE IF NOT EXISTS counts (owner TEXT, repo INTEGER, day TEXT, stars INTEGER, forks INTEGER, watchers INTEGER, PRIMARY KEY(owner,repo,day));

INSERT INTO latest (singleton, owner, stamp, payload) VALUES (
    1,
    'fictional-dev',
    '2026-04-20T09:30:00+00:00',
    '[
      {
        "id": 101,
        "name": "alpha-tool",
        "stars": 42,
        "forks": 7,
        "watchers": 3,
        "views": {
          "count": 120,
          "uniques": 48,
          "views": [
            {"timestamp": "2026-04-08T00:00:00Z", "count": 15, "uniques": 6},
            {"timestamp": "2026-04-18T00:00:00Z", "count": 45, "uniques": 18},
            {"timestamp": "2026-04-20T00:00:00Z", "count": 60, "uniques": 24}
          ]
        },
        "clones": {
          "count": 30,
          "uniques": 14,
          "clones": [
            {"timestamp": "2026-04-08T00:00:00Z", "count": 5, "uniques": 2},
            {"timestamp": "2026-04-18T00:00:00Z", "count": 10, "uniques": 5},
            {"timestamp": "2026-04-20T00:00:00Z", "count": 15, "uniques": 7}
          ]
        },
        "paths": [
          {"path": "/fictional-dev/alpha-tool", "title": "alpha-tool", "count": 85, "uniques": 34},
          {"path": "/fictional-dev/alpha-tool/blob/main/README.md", "title": "README", "count": 25, "uniques": 14}
        ],
        "referrers": [
          {"referrer": "example.org", "count": 40, "uniques": 18}
        ]
      },
      {
        "id": 202,
        "name": "beta-lib",
        "stars": 15,
        "forks": 2,
        "watchers": 1,
        "views": {
          "count": 12,
          "uniques": 5,
          "views": [
            {"timestamp": "2026-04-18T00:00:00Z", "count": 12, "uniques": 5}
          ]
        },
        "clones": {
          "count": 0,
          "uniques": 0,
          "clones": []
        },
        "paths": [],
        "referrers": []
      }
    ]'
);

INSERT INTO traffic (owner, repo, day, views, visitors, clones, cloners) VALUES
    ('fictional-dev', 101, '2026-03-01', 10, 4, 2, 1),
    ('fictional-dev', 101, '2026-03-15', 20, 9, 4, 2),
    ('fictional-dev', 101, '2026-04-08', 15, 6, 5, 2),
    ('fictional-dev', 101, '2026-04-18', 45, 18, 10, 5),
    ('fictional-dev', 101, '2026-04-20', 60, 24, 15, 7),
    ('fictional-dev', 202, '2026-04-18', 12, 5, NULL, NULL);

INSERT INTO counts (owner, repo, day, stars, forks, watchers) VALUES
    ('fictional-dev', 101, '2026-03-01', 28, 3, 1),
    ('fictional-dev', 101, '2026-03-15', 35, 5, 2),
    ('fictional-dev', 101, '2026-04-20', 42, 7, 3),
    ('fictional-dev', 202, '2026-03-01', 10, 1, 1),
    ('fictional-dev', 202, '2026-04-20', 15, 2, 1);
