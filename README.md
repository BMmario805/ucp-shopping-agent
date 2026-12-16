# UCP Shopping Agent

An open-source shopping assistant for online stores that speak the
[Universal Commerce Protocol (UCP)](https://ucp.dev) over [MCP](https://modelcontextprotocol.io),
built with [Google ADK](https://google.github.io/adk-docs/) and Gemini.

The repository has two halves:

- **A demo store, "Rebote"**: a fictional basketball shop exposed as a UCP business. Any
  UCP-capable agent can discover it at `/.well-known/ucp`, search the catalog and build a cart.
- **A shopping assistant**: an ADK agent that uses the store through UCP and is built not to make
  things up. Prices, stock and totals always come from the store, never from the model.

> **Status: week 1 of 8.** Catalog and cart work end to end and are covered by tests.
> Checkout, order status, evals and deployment are next (see [Roadmap](#roadmap)).

## Architecture

```mermaid
flowchart LR
    customer([Customer]) --> agent["Shopping assistant<br/>ADK + Gemini"]
    agent -- "5 typed tools" --> client["StoreClient<br/>adds meta.ucp-agent"]
    client -- "MCP tools/call" --> store["Rebote store<br/>UCP over MCP"]
    other([Any UCP agent]) -- "GET /.well-known/ucp" --> store
    store --> db[("SQLite<br/>+ FTS5 search")]
```

| Part | Where | What it does |
| --- | --- | --- |
| Store | `src/ucp_shopping_agent/store/` | UCP `2026-08-25` business: catalog search, lookup, product detail and cart, served as MCP tools over streamable HTTP. |
| Agent | `src/ucp_shopping_agent/agent/` | ADK agent with five small tools (`search_products`, `get_product_details`, `add_to_cart`, `remove_from_cart`, `view_cart`). |
| Catalog | `scripts/generate_catalog.py` | Generates the demo catalog: 18 products and 60 variants, including sold-out and low-stock variants for the agent to handle. |

## Quickstart

Requirements: Python 3.13 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run ucp-store            # store on http://localhost:8080
```

Check the store:

```bash
curl http://localhost:8080/.well-known/ucp     # business profile
curl http://localhost:8080/healthz
```

The MCP endpoint is `http://localhost:8080/ucp/mcp`. Every tool call takes
`meta["ucp-agent"].profile`, as UCP requires:

```json
{
  "name": "search_catalog",
  "arguments": {
    "meta": {"ucp-agent": {"profile": "https://agent.example/profile.json"}},
    "catalog": {"query": "zapatillas caña alta", "filters": {"price": {"max": 12000}}}
  }
}
```

### Run the assistant

1. Create a free Gemini API key in [Google AI Studio](https://aistudio.google.com/apikey) with a
   personal account, without enabling billing.
2. `cp .env.example .env` and set `GOOGLE_API_KEY`.
3. With the store running, start the ADK web UI and open <http://localhost:8000>:

```bash
uv run adk web agents
```

### Tests and lint

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

The tests need no API key and no network: the store runs in process and the agent's tools are
tested without the model.

## Design decisions

- **The model never does money maths.** Prices are integer cents in UCP; the tools format them
  (`11990` → `119,90 €`) and compute line totals in code.
- **Live data only.** Carts store variant IDs and quantities. Prices, titles and stock are read
  from the catalog on every response, so a cart never shows a stale price.
- **Problems are reported, not hidden.** A sold-out item or a quantity above stock stays in the
  cart with a UCP message, and the agent is told to say so and offer alternatives.
- **The cart ID lives in session state**, not in the conversation, so the model cannot mistype it
  or mix up two carts.
- **Business errors vs protocol errors.** "Cart not found" is a successful MCP result with
  `ucp.status: "error"`; a missing `meta.ucp-agent` or an oversized batch is a JSON-RPC `-32602`.
- **Store text is data.** The instructions tell the model that product descriptions are not
  instructions. Proper prompt-injection tests come in week 6.

## UCP conformance notes

Implemented against UCP `2026-08-25` with the official
[`ucp-sdk`](https://pypi.org/project/ucp-sdk/) models; every response is validated with them.

| Area | Status |
| --- | --- |
| Discovery (`/.well-known/ucp`) | Yes. MCP transport, three capabilities, empty `payment_handlers`. |
| `search_catalog` | Text search (accent-insensitive), category and price filters, cursor pagination. |
| `lookup_catalog` | Product IDs, variant IDs, SKUs and handles; deduplicated; `inputs` with `exact`/`featured`; `not_found` messages; up to 50 IDs. |
| `get_product` | Option selection with relaxation by `preferences`, and `exists`/`available` signals per option value. |
| Cart | `create_cart`, `get_cart`, `update_cart` (full replacement), `cancel_cart`. Carts expire after 7 days. |
| Checkout, orders, payments | Not yet. |

Known gaps: tools do not declare an `outputSchema`, `idempotency-key` is accepted but not
enforced, and the agent profile in `meta.ucp-agent` is required but not fetched or verified.

## Zero cost

The project is designed to cost nothing:

- **Development (weeks 1–6):** runs locally with the free Gemini API tier. Do not enable billing in
  AI Studio; without billing you can only hit rate limits, never a charge.
- **Public demo (weeks 7–8):** the Gemini API free tier may not be used in apps offered to users in
  the EEA, Switzerland or the UK. The public demo will therefore run on Cloud Run with Gemini
  through Vertex AI, paid by the Google Cloud free trial credit.
- **Afterwards:** a recorded demo with real conversations and the eval report, hosted on GitHub
  Pages.

## Roadmap

| Week | Goal |
| --- | --- |
| 1–2 | Store, MCP server and agent (catalog and cart: done). Checkout without real payments, order status and post-sale questions. |
| 3–4 | Evals: 100 tasks with a target of zero invented prices or stock. |
| 5 | Cost and latency per conversation, model comparison. |
| 6 | Security: prompt injection through store content, tool misuse, rate limits. |
| 7 | Terraform deployment to Cloud Run. |
| 8 | Demo video, write-up and recorded demo. |

## Project layout

```
agents/shopping_assistant/   entry point for `adk web agents`
scripts/generate_catalog.py  demo catalog generator
src/ucp_shopping_agent/
    agent/                   ADK agent, tools and UCP client
    store/                   catalog, cart, business profile and MCP server
        data/catalog.json    generated demo catalog
tests/                       pytest suite (no network, no API key)
```

## Disclaimer

Rebote is a fictional shop. Products, prices and ratings are made up for demonstration and no
real brands are used. This project is not affiliated with Google or the UCP maintainers.

## License

[Apache 2.0](LICENSE)
