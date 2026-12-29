"""A small in-memory Stripe for subscription tests.

It answers with the Stripe library's own objects, so the code under test reads
them exactly as it reads real ones.
"""

from types import SimpleNamespace

import stripe


def stripe_object(kind, **fields):
    return kind.construct_from(fields, "sk_test_placeholder")


def _list_object(items):
    return stripe_object(stripe.ListObject, object="list", data=items)


class FakeStripe:
    def __init__(self):
        self.customers, self.sessions = [], []
        self.subscriptions, self.invoices = {}, {}
        self.expired, self.cancelled, self.portals = [], [], []
        self.Customer = SimpleNamespace(create=self._create_customer)
        self.Subscription = SimpleNamespace(
            retrieve=self._subscription,
            list=self._list_subscriptions,
            cancel=self._cancel_subscription,
            modify=self._modify_subscription,
        )
        self.calls, self.held, self.voided = [], [], []
        self.Invoice = SimpleNamespace(
            retrieve=self._invoice,
            list=self._list_invoices,
            modify=lambda key, auto_advance: self.held.append((key, auto_advance)),
            void_invoice=self.voided.append,
        )
        self.checkout = SimpleNamespace(
            Session=SimpleNamespace(
                create=self._create_session,
                list=self._list_sessions,
                expire=self.expired.append,
            )
        )
        self.billing_portal = SimpleNamespace(
            Session=SimpleNamespace(create=self._create_portal)
        )

    # -- what a test sets up

    def add_subscription(self, key, *, user, customer="cus_1", **fields):
        self.subscriptions[key] = {
            "id": key,
            "customer": customer,
            "status": "active",
            "cancel_at_period_end": False,
            "cancel_at": None,
            "current_period_end": None,
            "ended_at": None,
            "metadata": {"user_id": str(user.pk), "purpose": "RECRUITING_PASS"},
            **fields,
        }

    def add_invoice(self, key, subscription, start, end, **fields):
        line = {
            "type": "subscription",
            "proration": False,
            "period": {"start": int(start.timestamp()), "end": int(end.timestamp())},
        }
        self.invoices[key] = {
            "id": key,
            "subscription": subscription,
            "status": "paid",
            "amount_paid": 5000,
            "currency": "usd",
            "lines": {"object": "list", "data": [line]},
            **fields,
        }

    # -- the API

    def _create_customer(self, **kwargs):
        self.customers.append(kwargs)
        return stripe_object(stripe.Customer, id=f"cus_{len(self.customers)}")

    def _subscription(self, key):
        return stripe_object(stripe.Subscription, **self.subscriptions[key])

    def _list_subscriptions(self, customer, status, limit):
        self.calls.append("list subscriptions")
        found = [
            self._subscription(key)
            for key, value in self.subscriptions.items()
            if value["customer"] == customer
        ]
        return _list_object(found)

    def _cancel_subscription(self, key):
        self.cancelled.append(key)
        self.subscriptions[key].update(status="canceled", ended_at=1_700_000_000)

    def _modify_subscription(self, key, **fields):
        self.subscriptions[key].update(fields)

    def _invoice(self, key):
        return stripe_object(stripe.Invoice, **self.invoices[key])

    def _create_session(self, **kwargs):
        self.sessions.append(kwargs)
        number = len(self.sessions)
        return stripe_object(
            stripe.checkout.Session,
            id=f"cs_{number}",
            url=f"https://checkout.stripe.test/cs_{number}",
        )

    def _list_invoices(self, subscription, status, limit):
        return _list_object(
            [
                self._invoice(key)
                for key, value in self.invoices.items()
                if (value["subscription"], value["status"]) == (subscription, status)
            ]
        )

    def _list_sessions(self, customer, status, limit):
        self.calls.append("list sessions")
        return _list_object([{"id": f"cs_{i + 1}"} for i in range(len(self.sessions))])

    def _create_portal(self, **kwargs):
        self.portals.append(kwargs)
        return stripe_object(
            stripe.billing_portal.Session, url="https://billing.stripe.test/p_1"
        )
