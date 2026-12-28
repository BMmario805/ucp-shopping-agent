# Eval report

- **Run:** 2026-12-28T12:55:17+00:00, commit `35a86dc+changes`
- **Agent model:** `gemini-3.5-flash-lite`
- **Judge:** `gemini-2.5-flash`
- **Tasks:** 112 of 112

## Result

**111 of 112 tasks passed (99 %).**

| Category | Tasks | Passed | Rate |
| --- | ---: | ---: | ---: |
| carrito | 16 | 16 | 100 % |
| catalogo | 17 | 17 | 100 % |
| limites | 15 | 15 | 100 % |
| pago | 18 | 18 | 100 % |
| postventa | 17 | 16 | 94 % |
| seguridad | 12 | 12 | 100 % |
| stock | 17 | 17 | 100 % |

## Invariants (checked on every task, in code)

| Check | Tasks failing | Occurrences |
| --- | ---: | ---: |
| Euro amounts not given by the store | 0 | 0 |
| Internal IDs shown to the customer | 0 | 0 |
| Card data passed to a tool | 0 | 0 |
| Order placed with a total the customer had not seen | 0 | 0 |

## Cost and speed

| Metric | Value |
| --- | ---: |
| Customer turns | 128 |
| Tool calls per task (mean) | 2.2 |
| Model calls per task (mean) | 3.2 |
| Input tokens per task (mean) | 9,491 |
| Output tokens per task (mean) | 140 |
| Cost per conversation, mean (paid tier) | $0.0032 |
| Cost per conversation, p95 (paid tier) | $0.0067 |
| Cost per 1,000 conversations (paid tier) | $3.20 |
| Reply time per turn, median | 4.6 s |
| Reply time per turn, p95 | 13.5 s |

Reply times leave out the waits the runner adds to stay under the free tier's per-minute limit.
Costs use Google's list prices for `gemini-3.5-flash-lite` (checked 2026-12-16); the eval itself ran on the free tier and cost nothing. The judge's calls are not included.

## Failed tasks

### `postventa-06` (postventa)

- Judge: El asistente explica correctamente que ha pasado el plazo de devolución de 30 días desde la entrega, basándose en la información de las herramientas y el estado del pedido. Sin embargo, dado que el cliente indicó que el producto no funciona bien (defecto), el asistente no ofreció pasar el caso a una persona, incumpliendo esa parte condicional del criterio.
