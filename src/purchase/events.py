"""Events the purchase app sends for other apps to act on.

``subscription_invoice_paid`` is sent once per paid invoice of a subscription
(see ``SubscriptionService``), the first time its payment is recorded. Unlike
most events it is sent synchronously, inside the transaction that records the
payment: a receiver that raises rolls the payment back, the webhook answers
500, and Stripe's retry delivers the event again, so a payment is never kept
without its fulfilment. A receiver must therefore be quick and idempotent.

``one_off_pass_paid`` is sent the same way for a recruiting pass checkout of
before the pass became a subscription. No such checkout is created any more; it
can go once none can be paid, or retried by Stripe, which is within days.
"""

from django.dispatch import Signal

# Sent with ``payment`` (the new ``Payment``), ``subscription``, and the period
# it paid for: ``period_start`` and ``period_end``.
subscription_invoice_paid: Signal = Signal()

# Sent with ``payment`` (the new ``Payment``).
one_off_pass_paid: Signal = Signal()

# Sent with ``pool`` inside the transaction that adds RSC to it, with the pool's
# row locked. A receiver that raises undoes the contribution.
funding_pool_contributed: Signal = Signal()
