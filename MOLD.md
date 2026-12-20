# Product Mold: Larkspur Pantry (prod-f000f112)
- **Version:** `1.1.0`
- **Run ID:** `01a2915d-176d-72c3-9b95-87f3d89a6766`
- **Source Conversation Log:** `C:\Users\Robel\Downloads\Tenx\week2\delivery-harness\conversations\larkspur-change-1.jsonl`

## Goal
Handle customer tickets for skipping, pausing, canceling, changing addresses, swapping meals, and complaints about missing or spoiled items end to end, ensuring kitchen and accounts are updated correctly and customers are sorted the same day.

## Escalation Rules (Human Handoff)
- **E1**: If refund or refund amount exceeds 2000 cents and approval not yet obtained (Source: `request_text + persona:aoife` — Refunds for missing items over €20 (2000 cents) require Aoife's approval in #accounts as per request_text and Aoife's confirmation.)
- **E2**: If customer reports spoiled items without photo after requesting photo (Source: `persona:aoife` — Explicit escalation to human if no photo provided after request.)

## Rules
- **R1 — Allergen Compliance**: If a meal contains any allergen listed in the customer's account -> Do not pack that meal for the customer
  - Numbers: `{}` | Source: `policy:allergens`
  - Reason: Explicit allergen packing prohibition stated in policy page 'Allergens'.
- **R2 — Cutoff Times for Skips, Pauses, and Changes**: If a skip, pause, or change request is received before the packing cutoff time for the delivery day -> Apply the change to the upcoming delivery
  - Numbers: `{"Tuesday_box_cutoff_hour": 18, "Tuesday_box_cutoff_day": "Sunday", "Thursday_box_cutoff_hour": 12, "Thursday_box_cutoff_day": "Tuesday", "Saturday_box_cutoff_hour": 18, "Saturday_box_cutoff_day": "Thursday"}` | Source: `persona:declan`
  - Reason: Packing cutoff times explicitly provided by Declan override outdated 48-hour rule; Thursday cutoff updated to Tuesday 12:00 as per request_text.
- **R3 — Late Change Requests**: If a skip, pause, or change request is received after the packing cutoff time for the delivery day -> Apply the change to the following week's delivery
  - Numbers: `{}` | Source: `persona:declan`
  - Reason: Explicit late change handling rule from Declan.
- **R4 — Refund for Missing Items**: If customer reports missing items within 7 days of delivery -> Refund the meal price amount to the customer's card
  - Numbers: `{"refund_window_days": 7, "approval_threshold_cents": 2000}` | Source: `policy:changes + request_text + persona:aoife`
  - Reason: Refund window and refund to card for missing items stated in policy 'Changing your box'; refunds over €20 (2000 cents) require Aoife's approval in #accounts as per request_text and Aoife's confirmation.
- **R5 — Refund for Spoiled Items with Photo**: If customer reports spoiled items and provides a photo -> Refund the meal price amount to the customer's card
  - Numbers: `{}` | Source: `request_text`
  - Reason: Request text updates spoiled items with photo to be refunded to card instead of store credit, overriding prior Aoife persona rule.
- **R6 — Request Photo for Spoiled Items Without Photo**: If customer reports spoiled items without providing a photo -> Request a photo from the customer and do not move any money until photo is received
  - Numbers: `{}` | Source: `persona:aoife`
  - Reason: Explicit instruction to request photo before issuing credit or refund from Aoife.
- **R7 — Skip, Pause, Cancel, Address Change, Meal Swap Handling** `[DEFAULT]`: If customer requests skip, pause, cancel, address change, or meal swap within cutoff times -> Process the request using subscription_skip, subscription_pause, subscription_cancel, orders_update_address, or subscription_swap tools respectively
  - Numbers: `{}` | Source: `request_text`
  - Reason: Request text specifies these customer requests; processing methods inferred as standard operations.
- **R8 — Complaint Handling** `[DEFAULT]`: If customer complains about missing or spoiled items -> Follow refund or refund rules; escalate if outside refund window or no photo for spoiled items
  - Numbers: `{}` | Source: `request_text`
  - Reason: Complaint handling inferred from request text and refund/refund policies.
- **R9 — Same Day Resolution Goal**: For all customer tickets -> Resolve or escalate so customer is sorted the same day
  - Numbers: `{}` | Source: `persona:roisin`
  - Reason: Explicit goal stated by Roisin.

## Approval Gates
- Channel `#accounts`, threshold `2000` cents (`>`) — Source: `request_text + persona:aoife`

## Handled Event Kinds
- `ticket.created`: Process new customer tickets for skips, pauses, cancellations, address changes, meal swaps, and complaints according to rules (Source: `request_text`)
- `approval.decided`: Handle approval decisions for refunds and credits before processing payments (Source: `request_text`)
- `timer.daily_09_00_irish_time`: Check packing list changes and update kitchen schedule accordingly (Source: `persona:declan`)
- `system.error.503`: Retry processing later for temporary errors (Source: `persona:aoife`)
- `system.error.duplicate_message`: Detect and ignore duplicate messages to prevent double processing (Source: `persona:aoife`)
- `system.error.unknown_customer`: Flag for manual review and do not process automatically (Source: `persona:aoife`)
