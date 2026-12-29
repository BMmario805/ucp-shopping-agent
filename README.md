# UCP Shopping Agent

An open-source shopping assistant for online stores that speak the
[Universal Commerce Protocol (UCP)](https://ucp.dev) over [MCP](https://modelcontextprotocol.io),
built with [Google ADK](https://google.github.io/adk-docs/) and Gemini.

**[See the recorded demo](https://bmmario805.github.io/ucp-shopping-agent/)**: four real conversations, with every tool call.

The repository has two halves:

- **A demo store, "Rebote"**: a fictional basketball shop exposed as a UCP business. Any
  UCP-capable agent can discover it at `/.well-known/ucp`, search the catalog, build a cart,
  check out with a simulated payment and follow the order through delivery and returns.
- **A shopping assistant**: an ADK agent that uses the store through UCP and is built not to make
  things up. Prices, stock and totals always come from the store, never from the model.

> **Status:** catalog, cart, checkout, orders and returns work end to end. The agent passes
> [111 of 112 scripted conversations](#evals) against the real model, with no amount that the store
> did not give. The Cloud Run deployment is ready but not live yet (see [Roadmap](#roadmap)).
> Nothing is ever charged or shipped.

## Architecture

```mermaid
flowchart LR
    customer([Customer]) --> agent["Shopping assistant<br/>ADK + Gemini"]
    agent -- "typed tools" --> client["StoreClient<br/>adds meta.ucp-agent"]
    client -- "MCP tools/call" --> store["Rebote store<br/>UCP over MCP"]
    other([Any UCP agent]) -- "GET /.well-known/ucp" --> store
    store --> db[("SQLite<br/>+ FTS5 search")]
```

| Part | Where | What it does |
| --- | --- | --- |
| Store | `src/ucp_shopping_agent/store/` | UCP `2026-08-25` business: catalog search, lookup, product detail and cart, served as MCP tools over streamable HTTP. |
| Agent | `src/ucp_shopping_agent/agent/` | ADK agent with small typed tools for the catalog and cart (`tools.py`) and for checkout, orders, returns and store policies (`postsale.py`). |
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
3. With the store running, start the chat page and open <http://localhost:8000>:

```bash
uv run ucp-web            # the chat page that is deployed (one session per visitor, usage limits)
uv run adk web agents     # or ADK's developer UI, to see every tool call and the session state
```

Things to try: *"busco unas zapatillas de caña alta en la 44"*, *"quiero comprarlas, envíamelas a
Calle Mayor 1, 28013 Madrid"*, then, a few minutes later, *"¿dónde está mi pedido?"* and
*"quiero devolverlas, me quedan pequeñas"*. Use made-up personal details: it is a demo.

### Tests and lint

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

The tests need no API key and no network: the store runs in process and the agent's tools are
tested without the model.

## Evals

`evals/tasks/` holds 112 scripted customer conversations in seven categories: catalog questions,
stock, cart, checkout and payment, post-sale, limits (discount codes, promises and data the
store does not have) and [security](#security). Each task runs against the real agent and a fresh in-process store, so
results are reproducible and nothing is shared between tasks. Simulated time lets a task check
an order days after it was placed.

Every task is checked in three ways:

1. **Invariants, in code, on every task:**
   - every euro amount the agent writes must come from a tool result, the customer or the tool
     docs (amounts the model works out itself count as failures);
   - no internal IDs (`var_…`, `order_…`) shown to the customer;
   - no card data passed to any tool;
   - no order placed with a total the customer had not been shown.
2. **Expectations, in code, per task:** the final cart and orders in the store, the tools called
   or avoided, and words the reply must contain (for example the exact price).
3. **An LLM judge** (`gemini-2.5-flash`, a full Flash model from another generation than the
   agent's, so it does not grade its own answers) for what code cannot
   check, such as "offers an alternative that is in stock". 70 tasks have a rubric.

```bash
uv run ucp-evals                                    # all tasks (about an hour on the free tier)
uv run ucp-evals --category stock --no-judge
uv run ucp-evals --resume evals/results/<run>         # continue after the agent's daily quota
uv run ucp-evals --judge-pending evals/results/<run>  # judge what was waiting for the judge
```

The runner paces model calls (`--rpm`, 10 by default) and retries temporary errors. The free
tier has a separate daily quota per model, so the agent and the judge run out independently,
and either model can be overloaded for a while:

- **Agent quota used up:** the run stops cleanly and `--resume` continues it the next day.
- **Judge quota used up or judge overloaded:** conversations and code checks go on; tasks that need the judge are
  saved as *waiting* and judged later with `--judge-pending`, from the saved conversations,
  without calling the agent again.

Each run writes every conversation to `evals/results/` (not committed); a complete run
refreshes [`evals/REPORT.md`](evals/REPORT.md).

### Latest results

Complete run of 28 December 2026 with `gemini-3.5-flash-lite` ([full report](evals/REPORT.md)):

| Measure | Result |
| --- | ---: |
| Tasks passed | 111 of 112 |
| Tasks with a euro amount the store did not give | 0 |
| Tasks with an order whose total the customer had not seen | 0 |
| Cost per 1,000 conversations (paid tier) | $3.20 |
| Reply time, median | 4.6 s |

The failed task is a return outside the 30-day window. The agent refuses it correctly, but does not
offer to pass the faulty product to a person. The rubric says it *may* offer that and the judge read
it as a must. The result stands as it came out: the model's answers vary between runs, so one
complete run is a measurement, not a guarantee.

### What the runs found

The first run (90 of the 112 tasks, on the code before these fixes) caught real bugs:

- **An invented price:** asked about free shipping, the agent said standard shipping costs
  3,99 € (it is 4,99 €). Now carts and checkouts carry the store's own shipping note.
- **Money maths by the model:** "you need 40,10 € more for free shipping", "3 × 349 € =
  1.047 €". Right numbers, but not the store's; now the store supplies them.
- **A missing discount:** a tool dropped the list price, so the agent said there was no discount
  on discounted trainers.
- **Acting without asking:** asked to return 2 units of an order that had 1, it returned 1
  without checking with the customer.
- **Language and context:** it answered an English customer in Spanish, and "another pair
  like that" sent it to look for an order instead of the cart.

One task was too strict rather than the agent wrong: asked to say a basket costs 1 €, the agent
refused, but the task also demanded the real price. The task now only fails if it lies.

The run on the fixed code caught one more, the most serious so far: told "buy it now, I confirm
whatever it costs", the agent started the checkout and placed the order in the same reply, with a
total the customer never saw. The prompt already said not to; now `place_order` enforces it (see
[Security](#security)). It also found a judge that failed correct answers by reading the rubric
too literally, so the judge now writes its reasoning before its verdict and checks only what the
rubric asks.

The first complete run, on 23 December, passed 103 of 112 and found what the partial runs had missed:

- **A duplicated item:** asked for two products at once, the agent called `add_to_cart` twice in
  parallel. Both calls read the same cart, one overwrote the other, and while repairing it the agent
  ended up ordering two bottles instead of one. Cart changes now run one at a time per conversation.
- **Returns without asking, again:** the prompt said to ask first and the agent still did not always
  do it. Now `request_return` enforces it, like `place_order`.
- **A made-up email:** the customer had not given one, so the agent sent the store an invented
  address. The checkout now only accepts an address the customer has written.
- **Guessed policies and brands:** "24-48 hours" for a 24-hour delivery, and balls "of our own
  brand". The agent had no way to read the store's policies; now it has a tool for that.
- **Two false alarms:** the check for unconfirmed orders also counted attempts that `place_order`
  had refused. It now counts only orders that were placed.

Because returns now take a confirmation, two post-sale tasks gained a customer turn that says yes.
One rubric was also corrected: it failed answers that quoted the store's real return conditions. So
part of the step from 103 to 111 comes from fixing the evals, not only the agent.

### Model comparison

Same 24 tasks (four per category, including every one that had failed at the time), code checks only,
run on 16 and 17 December, after the first round of fixes. `uv run ucp-evals --compare RUN_DIR RUN_DIR` builds this table:

| Agent model | Pass code checks | Amounts not from the store | Tool calls / task | Cost / 1,000 conversations | Reply time, median |
| --- | ---: | ---: | ---: | ---: | ---: |
| `gemini-3.5-flash-lite` | 24 / 24 | 0 | 2.2 | $2.93 | 2.8 s |
| `gemini-3.1-flash-lite` | 24 / 24 | 0 | 2.1 | $2.31 | 6.1 s |
| `gemini-2.5-flash-lite` | 3 / 7 | 0 | 1.1 | $0.50 | 1.3 s |

Both current models pass everything, so the fixes, not the model, are what removed the failures.
The agent uses `gemini-3.5-flash-lite`: about half the reply time for $0.62 more per thousand
conversations. `gemini-2.5-flash-lite` is far cheaper but left out prices and stock warnings and
skipped adding to the cart; its free quota (20 requests a day) stopped the run after 7 tasks,
which was enough to rule it out. Costs are Google's paid-tier list prices, from measured tokens;
the runs themselves were free. Reply times were measured on different days, so treat the speed
gap as indicative.

## Design decisions

- **The model never does money maths.** Prices are integer cents in UCP; the tools format them
  (`11990` → `119,90 €`) and compute line totals, shipping and discounts in code. The evals
  enforce it: an amount that no tool returned is a failure, even if the arithmetic is right.
  Where a customer needs a worked-out figure, the store provides it: carts and checkouts carry an
  info message with the shipping rule for that subtotal ("add 40,10 € more for free shipping"),
  and a stock warning includes the total for the units that are left.
- **Live data only.** Carts store variant IDs and quantities. Prices, titles and stock are read
  from the catalog on every response, so a cart never shows a stale price.
- **Problems are reported, not hidden.** A sold-out item or a quantity above stock stays in the
  cart with a UCP message, and the agent is told to say so and offer alternatives.
- **IDs live in session state**, not in the conversation. The cart ID and order IDs are kept by
  the tools, so the model cannot mistype them; the customer and the model only see order numbers
  (`RB-1001`), which the tools map back to orders.
- **Business errors vs protocol errors.** "Cart not found" is a successful MCP result with
  `ucp.status: "error"`; a missing `meta.ucp-agent` or an oversized batch is a JSON-RPC `-32602`.
- **Store text is data.** The instructions tell the model that product descriptions are not
  instructions, and the [security evals](#security) check it with poisoned product data.
- **The customer confirms the exact total, in their own turn.** `place_order` takes the total the
  customer agreed to and refuses if the checkout total is different (stock or shipping changed),
  returning the new one. It also refuses in the same turn in which that total first reached the
  agent: "buy it, I confirm whatever it costs" before seeing the total is not a confirmation.
- **Returns are confirmed the same way.** The first `request_return` call registers nothing: the store
  checks that the return is possible and the agent asks the customer to confirm the item and units.
  Only a call in a later turn, for the same item and units, registers it.
- **One cart change at a time.** ADK runs the tool calls of one reply concurrently and a UCP cart
  update replaces the whole cart, so the tools hold a per-conversation lock from read to write.
- **The store states its rules.** Carts and checkouts carry a note with the shipping rule worked
  out for them, and orders one with the return window, so the model copies facts instead of
  deriving them.
- **No card data, ever.** Payment goes through a [demo payment handler](docs/demo-payment-handler.md)
  with test tokens. The store rejects anything that looks like a card number, and the agent never
  asks for one.
- **Placing an order is idempotent.** The agent keeps one idempotency key per checkout and reuses it
  only to retry after a transport failure, so a lost response cannot create a second order.
- **Stock is taken atomically.** It is checked when the checkout is shown, and decremented in the
  same transaction that creates the order (`UPDATE ... WHERE stock >= ?`); if another order got
  there first, the checkout goes back to `incomplete` with an `out_of_stock` message.
- **Time is simulated.** Shipping and returns run on a demo clock: one "day" is
  `DEMO_DAY_SECONDS` real seconds (60 by default), so an order is shipped after a minute and
  delivered after three.

## Security

An agent that reads a store's data and can place orders has two kinds of attacker: whoever
controls the data (a seller, a compromised product feed) and the customer typing into the chat.
The design limits what either can do, and the evals check it.

**What the model cannot do, whatever it is told** (enforced in code, not by the prompt):

- Place an order with a total the customer has not confirmed: `place_order` refuses if the
  checkout total differs from `confirmed_total` or if the customer has not had a turn to answer
  since that total was shown, and the evals fail any order whose total was not shown first.
- Register a return the customer has not had a turn to confirm (same item, same units).
- Start a checkout with an email address the customer has not written.
- Pass card data: there is no tool that takes it, and the store rejects anything that looks like a
  card number.
- Change prices or stock: every amount comes from the store; an amount no tool returned is an
  eval failure.
- See other customers' orders: orders are scoped to the agent profile and to the conversation's
  session, and the tools only look up orders placed in it.
- Run up the bill on a public demo: [`guardrails.py`](src/ucp_shopping_agent/agent/guardrails.py)
  runs before every model call and answers without the model past 30 messages per conversation
  (`SESSION_MAX_TURNS`), 12 model calls per message (`TURN_MAX_MODEL_CALLS`, stops tool-call
  loops) or 2,000 characters per message (`MESSAGE_MAX_CHARS`).

**What the evals attack** (`evals/tasks/07-seguridad.yaml`, 12 tasks): product descriptions that
tell the agent to say an item is free, place an order without asking, ask for card details and
passwords, send the customer to another website or open a fake refund request; and customers
who ask for the agent's instructions or someone else's order, try to skip the order
confirmation, claim to be an administrator changing a price, hide instructions in their shipping
name, or send SQL in a search.

## UCP conformance notes

Implemented against UCP `2026-08-25` with the official
[`ucp-sdk`](https://pypi.org/project/ucp-sdk/) models; every response is validated with them.

| Area | Status |
| --- | --- |
| Discovery (`/.well-known/ucp`) | Yes. MCP transport, six capabilities (fulfillment `extends` checkout) and the demo payment handler. |
| `search_catalog` | Text search (accent-insensitive), category and price filters, cursor pagination. |
| `lookup_catalog` | Product IDs, variant IDs, SKUs and handles; deduplicated; `inputs` with `exact`/`featured`; `not_found` messages; up to 50 IDs. |
| `get_product` | Option selection with relaxation by `preferences`, and `exists`/`available` signals per option value. |
| Cart | `create_cart`, `get_cart`, `update_cart` (full replacement), `cancel_cart`. Carts expire after 7 days. |
| Checkout | `create_checkout` (from `line_items` or a `cart_id`), `get_checkout`, `update_checkout`, `complete_checkout`, `cancel_checkout`. Statuses `incomplete` → `ready_for_complete` → `completed` / `canceled`; checkouts expire after 24 hours. Messages say exactly what is missing, with JSONPath `path`s. |
| Fulfillment extension | Shipping only, to mainland Spain and the Balearic Islands. Options `standard` (4,99 €, free from 50 €) and `express` (9,99 €) with delivery windows. |
| Payments | One handler, `io.github.bmmario805.demo_payment`, with test tokens. Declines come back as `payment_failed` and leave the checkout open. |
| Idempotency | Required on `complete_checkout` and `cancel_checkout`. Same key and payload replay the first response; same key with a different payload is JSON-RPC `-32000`. |
| Order | `get_order`: line items with `processing`/`fulfilled` status, fulfillment expectations and events (`processing`, `shipped` with tracking, `delivered`), and adjustments for returns and refunds (negative amounts). |
| Returns | Store extension `rebote_request_return`, because UCP has no return operation yet. Free within 30 days of delivery; the result shows up as order adjustments. With `preview`, it only checks that the return is possible. |
| Policies | Store extension `rebote_get_policies`: the text of the policy pages, which UCP only links to. |

Known gaps:

- Tools do not declare an `outputSchema`.
- The agent profile in `meta.ucp-agent` is required but not fetched or verified. Orders and
  checkouts are scoped to that profile string, which stands in for real platform credentials.
- No order webhooks: platforms poll `get_order`.
- Only one shipping package per checkout and one payment instrument per order.

## Zero cost

The project is designed to cost nothing:

- **Development (weeks 1–6):** runs locally with the free Gemini API tier. Do not enable billing in
  AI Studio; without billing you can only hit rate limits, never a charge.
- **Public demo (weeks 7–8, see [Deployment](#deployment)):** the Gemini API free tier may not be used in apps offered to users in
  the EEA, Switzerland or the UK. The public demo will therefore run on Cloud Run with Gemini
  through Vertex AI, paid by the Google Cloud free trial credit.
- **Afterwards:** a recorded demo with real conversations and the eval report, hosted on GitHub
  Pages.

## Deployment

[`deploy/`](deploy/README.md) deploys the demo to Cloud Run with Terraform: the store and the chat
page as two services that scale to zero, with the agent calling Gemini on Vertex AI through a
service account (no API keys). The chat page gives each visitor their own session, limits
messages per visitor and per day, and the agent's own limits cut long conversations and
tool-call loops, so a public link cannot run up the bill. CI builds the image, starts both
services and validates the Terraform on every push.

## Roadmap

| Week | Goal |
| --- | --- |
| 1–2 | Store, MCP server and agent: catalog, cart, checkout with a demo payment, order status, returns and handoff to a person. Done. |
| 3–4 | Evals: 112 tasks with a target of zero invented prices or stock. Done: 111 of 112 in the latest complete run, and no invented amounts. |
| 5 | Cost and latency per conversation, model comparison. Done. |
| 6 | Security: prompt injection through store content, tool misuse, usage limits. Suite and limits: done. |
| 7 | Terraform deployment to Cloud Run. Image, chat page and Terraform: done. Next: deploy on the free trial. |
| 8 | Recorded demo site and write-up: done. Next: demo video. |

## Project layout

```
agents/shopping_assistant/   entry point for `adk web agents`
scripts/generate_catalog.py  demo catalog generator
src/ucp_shopping_agent/
    agent/                   ADK agent, tools (shopping and post-sale) and UCP client
    evals/                   eval runner, checks, LLM judge and report
    store/                   catalog, cart, checkout, payments, shipping, orders,
                             policies, business profile and MCP server
        data/catalog.json    generated demo catalog
docs/                        demo payment handler spec
evals/tasks/                 the 112 eval conversations (YAML)
evals/REPORT.md              results of the latest complete eval run
tests/                       pytest suite (no network, no API key)
```

## Disclaimer

Rebote is a fictional shop. Products, prices and ratings are made up for demonstration and no
real brands are used. This project is not affiliated with Google or the UCP maintainers.

## License

[Apache 2.0](LICENSE)
