from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase

from utils.locking import LOCK_TIMEOUT, Lease, acquire, extend, name, release


class TestLockingFunctions(TestCase):
    @patch("django.core.cache.cache.add")
    def test_acquire_lock_success(self, mock_add):
        """
        Test that acquiring a lock is successful when the key does not exist.
        """
        # Arrange
        mock_add.return_value = True
        lock_key = name("test_lock")

        # Act
        actual = acquire(lock_key, timeout=LOCK_TIMEOUT)

        # Assert
        self.assertTrue(actual)
        mock_add.assert_called_once_with(lock_key, True, LOCK_TIMEOUT)

    @patch("django.core.cache.cache.add")
    def test_acquire_lock_failure(self, mock_add):
        """
        Test that acquiring a lock is unsuccessful when the key already exists.
        """
        # Arrange
        mock_add.return_value = False
        lock_key = name("test_lock")

        # Act
        actual = acquire(lock_key, timeout=LOCK_TIMEOUT)

        # Assert
        self.assertFalse(actual)
        mock_add.assert_called_once_with(lock_key, True, LOCK_TIMEOUT)

    @patch("django.core.cache.cache.touch")
    def test_extend_lock_success(self, mock_touch):
        """
        Test that extending a lock is successful when the key exists.
        """
        # Arrange
        mock_touch.return_value = True
        lock_key = name("test_lock")

        # Act
        actual = extend(lock_key, timeout=LOCK_TIMEOUT)

        # Assert
        self.assertTrue(actual)
        mock_touch.assert_called_once_with(lock_key, LOCK_TIMEOUT)

    @patch("django.core.cache.cache.touch")
    def test_extend_lock_failure(self, mock_touch):
        """
        Test that extending a lock is unsuccessful when the key does not exist.
        """
        # Arrange
        mock_touch.return_value = False
        lock_key = name("test_lock")

        # Act
        actual = extend(lock_key, timeout=LOCK_TIMEOUT)

        # Assert
        self.assertFalse(actual)
        mock_touch.assert_called_once_with(lock_key, LOCK_TIMEOUT)

    @patch("django.core.cache.cache.delete")
    def test_release_lock(self, mock_delete):
        """
        Test that releasing a lock is successful.
        """
        # Arrange
        lock_key = name("test_lock")

        # Act
        release(lock_key)

        # Assert
        mock_delete.assert_called_once_with(lock_key)

    def test_name_function(self):
        """
        Test that the name function formats the lock key correctly.
        """
        # Act
        result = name("test_lock")

        # Assert
        self.assertEqual(result, "lock:test_lock")


class TestLease(TestCase):
    def setUp(self):
        cache.clear()
        self.lock_key = name("test_lease")

    def tearDown(self):
        cache.clear()

    def _expire_and_hand_over(self) -> Lease:
        cache.delete(self.lock_key)
        successor = Lease(self.lock_key)
        successor.acquire()
        return successor

    def test_acquire_fails_while_another_lease_holds_the_lock(self):
        # Arrange
        Lease(self.lock_key).acquire()

        # Act
        actual = Lease(self.lock_key).acquire()

        # Assert
        self.assertFalse(actual)

    def test_renew_succeeds_for_the_holder(self):
        # Arrange
        lease = Lease(self.lock_key)
        lease.acquire()

        # Act
        actual = lease.renew()

        # Assert
        self.assertTrue(actual)

    def test_renew_fails_after_another_lease_took_over(self):
        # Arrange
        lease = Lease(self.lock_key)
        lease.acquire()
        self._expire_and_hand_over()

        # Act
        actual = lease.renew()

        # Assert
        self.assertFalse(actual)

    def test_release_frees_the_lock(self):
        # Arrange
        lease = Lease(self.lock_key)
        lease.acquire()

        # Act
        lease.release()

        # Assert
        self.assertTrue(Lease(self.lock_key).acquire())

    def test_release_keeps_the_lock_of_a_lease_that_took_over(self):
        # Arrange
        lease = Lease(self.lock_key)
        lease.acquire()
        successor = self._expire_and_hand_over()

        # Act
        lease.release()

        # Assert
        self.assertTrue(successor.renew())
