# Security policy

Please report security issues through [GitHub's private reporting form](https://github.com/ay-mich/kleio/security/advisories/new). If the form is unavailable, open a public issue asking for a private contact channel and omit the vulnerability details.

Include the Kleio revision, Python version, operating system and a minimal reproduction with fictional data. Never attach credentials, authorization headers, a real traffic database or an unredacted log.

Kleio is maintained on the main branch. Use a trusted installation and a user-private directory for history. Keep the SQLite database, exports and scheduled logs out of source control. Anyone who can read these files can see the data they contain.
