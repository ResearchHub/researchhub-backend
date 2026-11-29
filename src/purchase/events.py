"""Events the purchase app sends for other apps to act on.

``subscription_invoice_paid`` is sent once per paid invoice of a subscription
(see ``SubscriptionService``), the first time its payment is recorded. Unlike
most events it is sent synchronously, inside the transaction that records the
payment: a receiver that raises rolls the payment back, the webhook answers
500, and Stripe's retry delivers the event again, so a payment is never kept
without its fulfilment. A receiver must therefore be quick and idempotent.
"""

from django.dispatch import Signal

# Sent with ``payment`` (the new ``Payment``), ``subscription``, and the period
# it paid for: ``period_start`` and ``period_end``.
subscription_invoice_paid: Signal = Signal()
