import secrets
import string
import threading
import time
from unittest.mock import MagicMock, patch

from django.db import connection, connections
from django.test import TestCase, TransactionTestCase

from user.models import User


def generate_password(length=16):
    """
    Generates a password with at least one letter, one digit and one special character.
    """
    special_chars = "!@#$%^&*?"

    return "".join(
        secrets.choice(string.ascii_letters)  # 1 letter
        + secrets.choice(string.digits)  # 1 digit
        + secrets.choice(special_chars)  # 1 special char
        + "".join(
            secrets.choice(string.ascii_letters + string.digits + special_chars)
            for _ in range(length - 3)
        )
    )


def create_test_user(
    first_name="Test",
    last_name="User",
    email="test@example.com",
    password=None,
):
    """Create a test user with the given parameters."""
    return User.objects.create(
        first_name=first_name,
        last_name=last_name,
        email=email,
        password=password or generate_password(),
    )


class AWSMockMixin:
    """
    A mixin that automatically mocks AWS client creation.

    This prevents tests from making real AWS API calls and speeds up test execution.
    The mock client is available as `self.mock_aws_client` for assertions.

    Usage:
        class MyTest(AWSMockMixin, TestCase):
            def test_something(self):
                # AWS calls are automatically mocked
                # Access the mock via self.mock_aws_client
                pass

        # For transaction tests:
        class MyTransactionTest(AWSMockMixin, TransactionTestCase):
            pass
    """

    def setUp(self):
        super().setUp()
        self.mock_aws_client = MagicMock()
        # Patch boto3.Session.client to catch all AWS client creation
        self.aws_patcher = patch(
            "boto3.Session.client", return_value=self.mock_aws_client
        )
        self.mock_boto3_client = self.aws_patcher.start()

        self.addCleanup(self.aws_patcher.stop)


# Convenience classes for common use cases
class AWSMockTestCase(AWSMockMixin, TestCase):
    """TestCase with AWS mocking during class fixtures and individual tests."""

    @classmethod
    def setUpClass(cls):
        with patch("boto3.Session.client"):
            super().setUpClass()


class AWSMockTransactionTestCase(AWSMockMixin, TransactionTestCase):
    """TransactionTestCase with AWS mocking. For tests needing on_commit hooks."""


def run_concurrently(*callables, expected=(), timeout=30):
    """
    Run each callable in its own thread and database connection, started together.

    Returns one outcome per callable, in order: what it returned, or what it
    raised if that is one of the `expected` exception types. Anything else raised,
    and any callable still running after `timeout` seconds, fails the test with an
    exception group.

    Needs a TransactionTestCase: other connections cannot see the uncommitted rows
    of a TestCase.
    """
    start = threading.Barrier(len(callables), timeout=timeout)
    backend_pids = [None] * len(callables)
    outcomes = [None] * len(callables)
    errors = []

    def run(index, call):
        try:
            connection.ensure_connection()
            backend_pids[index] = connection.connection.info.backend_pid
            start.wait()
            outcomes[index] = call()
        except BaseException as error:
            outcomes[index] = error
            if not isinstance(error, expected):
                errors.append(error)
        finally:
            connections.close_all()

    threads = [
        threading.Thread(target=run, args=item, daemon=True)
        for item in enumerate(callables)
    ]
    deadline = time.monotonic() + timeout
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(0, deadline - time.monotonic()))

    stuck = [index for index, thread in enumerate(threads) if thread.is_alive()]
    for index in stuck:
        # Frees its locks, which would hang the flush that ends the test, and makes
        # it raise from the query it was waiting on.
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_terminate_backend(%s)", [backend_pids[index]])
        threads[index].join(5)
    if stuck:
        errors.append(TimeoutError(f"Callables {stuck} did not finish in {timeout}s"))
    if errors:
        raise BaseExceptionGroup("Concurrent callables failed", errors)
    return outcomes
