# Demo payment handler

`io.github.bmmario805.demo_payment` is the only payment handler of the Rebote demo store. It
exists so that agents can go through a complete UCP checkout without any money or card data
involved. **Nothing is ever charged.**

## Declaration

Advertised in the business profile (`/.well-known/ucp`) and in every checkout response under
`ucp.payment_handlers`:

```json
{
  "io.github.bmmario805.demo_payment": [
    {
      "id": "demo_pay",
      "version": "2026-08-25",
      "spec": "https://github.com/BMmario805/ucp-shopping-agent/blob/main/docs/demo-payment-handler.md",
      "available_instruments": [{ "type": "demo" }],
      "config": {
        "environment": "sandbox",
        "test_tokens": {
          "approved": "tok_demo_approved",
          "declined": "tok_demo_declined"
        }
      }
    }
  ]
}
```

## Instrument

Send exactly one instrument in `complete_checkout`:

```json
{
  "payment": {
    "instruments": [
      {
        "id": "pi_1",
        "handler_id": "demo_pay",
        "type": "demo",
        "credential": { "type": "demo_token", "token": "tok_demo_approved" }
      }
    ]
  }
}
```

There is no tokenization step: the platform uses one of the published test tokens directly.

## Outcomes

| Token | Result |
| --- | --- |
| `tok_demo_approved` | Approved. The order is created and the instrument is echoed back with `display.description` = "Pago de demostración (no se ha cobrado nada)". |
| `tok_demo_declined` | Declined. The checkout stays `incomplete` with a recoverable `payment_failed` message; it can be completed later with the approved token (and a new idempotency key). |
| anything else | Rejected with `payment_failed`. |

The handler also answers `payment_failed` when:

- there is not exactly one instrument;
- `handler_id`, `type` or `credential.type` do not match the values above;
- **any field contains something that looks like a card number** (13–19 digits, with or without
  spaces or dashes). The demo must never receive real card data, so it is refused before anything
  else is checked.

## Why it is not a real handler

The goal of the project is to show the agent side of UCP: discovery, checkout states, messages,
idempotency and orders. A real handler (a payment service provider's tokenizer) would need an
account, PCI scope and real money, which a public demo should not have. Swapping it for one later
only changes `store/payments.py` and the profile.
