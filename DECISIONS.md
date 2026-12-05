# Gatehouse decisions

These choices apply where the kickoff brief leaves implementation or response details open.

## Organizer rulings

- **Email verification.** The organizer confirmed that registration requires no mailbox verification. Gatehouse issues a bearer token at registration and uses the registered email for imported tickets and staff membership without a mailbox challenge.
- **Unpaid orders.** The organizer confirmed that `max_per_order` applies independently to each ticket type in each order. With 20 Adult tickets available and a per-order limit of 10, one buyer may hold two pending orders of 10 using distinct idempotency keys. Replaying a successful key returns its original order. A fresh request for another unit then receives `409 sold_out`.

## Implementation choices

- Email addresses are stripped of surrounding whitespace and stored in lowercase. Holder and buyer remain separate identities, so a complimentary ticket can be claimed by email through the holder’s account.
- If logout commits before a valid caller-requested change takes its session lock, the request returns `401`. Once the write has locked its session, logout waits for that transaction to finish. Other sessions for the same user stay valid. A waitlist position read may refresh expired holds and promote the next buyer using the same deadline and queue rules as the background worker.
- Event edits that change only the time zone retain the displayed wall times and recompute UTC. Wall times use minute precision unless seconds or fractions are needed. A sales window includes its start and excludes its end.
- Public and administrative lists use a stable `(created_at, id)` order. Cursors are authenticated and scoped to the route, filters and bearer session. A cursor remains valid across restarts.
- Prices are captured on order lines when the hold begins. A later ticket-type edit cannot change a held order’s total or a refund’s value.
- Free checkout can prepare up to 100 tickets per request before reserving stock when every requested type has at least eight baskets’ worth available and the event has no pending orders. This bounds the work that a competing order might cause to roll back. Larger valid baskets, scarce inventory, and events with pending orders use the reserve-first path. Both paths apply the same per-type limits, sale windows, and idempotency rules.
- Idempotency records are scoped to the caller, operation, and key. The fingerprint includes the target resource and normalized input. New order records retain a versioned order ID indefinitely. Issued tickets and order lines preserve the original holder, code, creation time, quantity and price. Replay uses those fields with the original order and ticket statuses, even after payment, check-in or refund. Earlier order records and refund records retain their full responses. Duplicate ticket IDs within one refund are invalid.
- Event cancellation writes one refund per order with a positive outstanding refund amount. It also voids complimentary and zero-price tickets. Entirely free orders close as refunded on event cancellation without a monetary entry.
- Waitlist promotion uses the current type price. A promoted buyer gets one unit for each queue entry. Increasing a type’s configured capacity is a catalog edit. Automatic promotions follow the release causes listed in the brief.
- A CSV row that names multiple ticket types with the same name is ambiguous and receives a row error. The importer accepts a UTF-8 BOM. Export prefixes potential spreadsheet formulas with an apostrophe and quotes CSV using the standard library.
- Covers are stored as bytes in PostgreSQL. Their stable public URL follows event visibility. A cancelled event is closed to new complimentary admissions and cover edits.
- Webhook attempts preserve the logical event ID and exact body on retry. A worker interruption after a claim can leave a null response status. The worker can retry after the claim expires, subject to the five-attempt limit. Deleting a subscription removes its queued jobs and attempt history.
- A lead adding someone to a team must lead one subtree containing both the destination and one of that user’s existing teams. A subscription created by a lead stays attached to that user. Each triggering transaction selects recipients using the current team hierarchy. Previously queued deliveries keep their recipients.
- The Teams addendum leaves name length open. Gatehouse applies the existing 512-character organization-name limit to new team names and renames. Teams created before the limit retain their stored names.
- Compose stores the generated runtime password in a separate volume from application data. The migration role uses a private Unix socket. The API and worker use the runtime role, which has read and append access to the ledger. Application logs omit request bodies and authentication headers.

## Promo codes, reserved seats, fees and transfers

- A buyer who has already used a code receives `promo_code_already_used` even when the redemption also filled the event quota. An unpaid hold stops consuming the redemption at its deadline. Promo edits and new redemptions take the same event lock.
- Checkout matches codes and seat labels case-insensitively. Reordering or splitting lines for the same seats preserves the idempotency fingerprint. Order lines retain the seat spelling from the catalog. Checkouts with a promo, seat selection or service fee reserve inventory before fulfillment.
- Order creation fixes each ticket’s discounted price, fee and tax. Event cancellation also pays back any fee retained by an earlier refund of the same ticket. A separate ledger entry records the additional amount and the ticket records the lifetime refund.
- When several seats become available together, the first waitlisted buyer gets the first available seat in catalog order. Addendum B specifies a pending order for a promoted seat, including a seat with a zero total. Direct zero-total purchases still issue tickets immediately.
- A transfer response omits the rotated code because its caller has just passed on the ticket. Buyer order views omit the current code of a ticket held by someone else. The recipient can retrieve the ticket after registering with the same email. The transfer supplies only a destination email. Attendee records use it as the new holder’s display name too, so the sender cannot learn whether the recipient has registered or obtain a private profile name.
- Exact historical checkout replay returns the code and holder at issuance. A transfer permanently invalidates that admission code. Upgrades preserve both the original full receipts and pre-addendum compact receipts in their original response shape.
