# Examples: project `Acme`

## Admin setup

1. Start the stack (`docker compose up -d`) and log in with the admin token
2. **Projects** → **New project**
   - Name: `Acme`
   - Description: `Acme ERP / web platform`
3. **Users** → **Create user**
   - Username: `alice`
   - Display name: `Alice`
   - Initial projects: `Acme`
4. Copy the one-time token into your MCP client config (for example Cursor `mcp.json`, URL `http://127.0.0.1:8765/mcp` or your own hostname)

## MCP: save architecture

```json
{
  "name": "memory_save",
  "arguments": {
    "project": "Acme",
    "category": "architecture",
    "content": "Acme ERP uses a layered service architecture with SQL Server as the system of record.",
    "importance": 5,
    "source": "developer_confirmed"
  }
}
```

## MCP: load context

```json
{
  "name": "memory_context",
  "arguments": {
    "project": "Acme"
  }
}
```

Response includes `memories` and compact `context_text`.

## MCP: hybrid search (default)

Natural language is fine — exact stored wording is not required:

```json
{
  "name": "memory_search",
  "arguments": {
    "query": "How is Acme layered with SQL Server?",
    "project": "Acme",
    "limit": 10
  }
}
```

## MCP: keyword-only or semantic-only

```json
{
  "name": "memory_search",
  "arguments": {
    "query": "SQL Server layered",
    "project": "Acme",
    "mode": "keyword",
    "limit": 10
  }
}
```

```json
{
  "name": "memory_search",
  "arguments": {
    "query": "order transaction deadlock locking",
    "project": "Acme",
    "mode": "semantic",
    "limit": 10
  }
}
```

## MCP: analyze → commit (AI-inferred)

Duplicate of an existing EF6 fact → IGNORE:

```json
{
  "name": "memory_analyze",
  "arguments": {
    "project": "Acme",
    "category": "architecture",
    "content": "Entity Framework 6 is used for the Acme data layer.",
    "source": "ai_inferred"
  }
}
```

SQL Server year change with stronger/equal authority → SUPERSEDE, then commit:

```json
{
  "name": "memory_analyze",
  "arguments": {
    "project": "Acme",
    "category": "database",
    "content": "Production OLTP uses SQL Server 2022.",
    "importance": 5,
    "source": "project_file"
  }
}
```

```json
{
  "name": "memory_commit",
  "arguments": {
    "project": "Acme",
    "category": "database",
    "content": "Production OLTP uses SQL Server 2022.",
    "action": "SUPERSEDE",
    "importance": 5,
    "source": "project_file",
    "existing_memory_id": 42
  }
}
```

Novel durable stock rule → SAVE; debug noise → IGNORE (non-durable).

## MCP: update importance

```json
{
  "name": "memory_update",
  "arguments": {
    "memory_id": 1,
    "importance": "5"
  }
}
```

## MCP: supersede a decision

```json
{
  "name": "memory_supersede",
  "arguments": {
    "memory_id": 1,
    "replacement_content": "Acme ERP uses modular services with clear bounded contexts; SQL Server remains the system of record."
  }
}
```

## MCP: delete

```json
{
  "name": "memory_delete",
  "arguments": {
    "memory_id": 2
  }
}
```

## HTTP API equivalent

```powershell
$token = "PASTE_TOKEN"
$h = @{ Authorization = "Bearer $token" }
Invoke-RestMethod -Method POST -Uri http://127.0.0.1:8765/api/save -Headers $h -ContentType "application/json" -Body (@{
  project = "Acme"
  category = "convention"
  content = "C# hosts use Microsoft.Extensions.DependencyInjection"
  importance = 4
  source = "developer_confirmed"
} | ConvertTo-Json)
Invoke-RestMethod -Uri "http://127.0.0.1:8765/api/context?project=Acme" -Headers $h
Invoke-RestMethod -Uri "http://127.0.0.1:8765/api/search?q=DependencyInjection&project=Acme&mode=hybrid" -Headers $h
```

## UI path

1. Log in as `alice`
2. **Memories** → filter project `Acme`
3. **New** → save a convention or bug-fix memory (note Embed badge after save)
4. **Search** → Mode `hybrid` → query like `dependency injection`
5. Open a memory → **Supersede** when the rule changes
