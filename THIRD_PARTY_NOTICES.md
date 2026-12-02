# Third-party notices

CentralBrain includes or depends on the following third-party software.
License identifiers are taken from each package's installed metadata
(`License-Expression` or `License`). CentralBrain itself is licensed under
the MIT License; see [LICENSE](LICENSE) (copyright © 2026 Mahtab).

Generated from installed package metadata on 23 November 2026,
for the packages listed in `requirements.txt`. Transitive dependencies have
their own licenses; consult each package's metadata or upstream repository
for the full text.

| Package | Version recorded | License (from metadata) | Homepage |
|---------|------------------|-------------------------|----------|
| alembic | 1.20.1 | MIT | https://alembic.sqlalchemy.org |
| fastembed | 0.9.1 | Apache-2.0 | https://github.com/qdrant/fastembed |
| httpx | 0.28.1 | BSD-3-Clause | https://github.com/encode/httpx |
| langgraph | 1.2.24 | MIT | https://docs.langchain.com/oss/python/langgraph/overview |
| mcp | 1.30.0 | MIT | https://modelcontextprotocol.io |
| pgvector | 0.5.1 | MIT | https://github.com/pgvector/pgvector-python |
| psycopg | 3.3.9 | LGPL-3.0-only | https://psycopg.org/ |
| psycopg-binary | 3.3.9 | LGPL-3.0-only | https://psycopg.org/ |
| pytest | 9.2.0 | MIT | https://docs.pytest.org/en/latest/ |
| pytest-asyncio | 1.5.0 | Apache-2.0 | https://github.com/pytest-dev/pytest-asyncio |
| redis | 8.1.0 | MIT | https://github.com/redis/redis-py |
| uvicorn | 0.54.0 | BSD-3-Clause | https://uvicorn.dev/ |

## Container images and OS packages

Published images also include software from these upstream projects. See each
project's license for terms:

- `python:3.12-slim-bookworm` (Python Software Foundation; Debian packages under their respective licenses)
- `pgvector/pgvector:pg16` (pgvector and PostgreSQL)
- `redis:7-alpine` (Redis)
- `dpage/pgadmin4` (pgAdmin)
- `ollama/ollama` (optional `--profile ollama`)
- `cloudflare/cloudflared` (optional `--profile tunnel`)
- `gosu` in the all-in-one image

Debian packages in the slim base image are distributed under the licenses
recorded in each package's `/usr/share/doc/*/copyright` inside the image.

## Notice

This list was produced automatically from package metadata and may lag a
rebuild. If a metadata field is empty or incomplete, the upstream project
is the authority. Graphify is not bundled in this release.
