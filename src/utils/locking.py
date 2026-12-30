import uuid

from django.core.cache import cache

LOCK_TIMEOUT = 3600


def name(lock_key: str) -> str:
    """
    Get a lock key including the specified string.
    """
    return f"lock:{lock_key}"


def acquire(lock_key: str, timeout: int = LOCK_TIMEOUT) -> bool:
    """
    Acquire a lock using the specified name.
    Parameters:
        lock_key (str): The name of the lock.
        timeout (int): The lock timeout in seconds.

    Returns:
        bool: True if the lock was acquired, False otherwise.
    """
    return cache.add(lock_key, True, timeout)


def extend(lock_key: str, timeout: int = LOCK_TIMEOUT) -> bool:
    """
    Extend the lock using the specified name.

    Parameters:
        lock_key (str): The name of the lock.
        timeout (int): The lock timeout in seconds.

    Returns:
        bool: True if the lock was extended, False otherwise.
    """
    return cache.touch(lock_key, timeout)


def release(lock_key: str) -> None:
    """
    Release the lock using the specified name.

    Parameters:
        lock_key (str): The name of the lock.
    """
    cache.delete(lock_key)


class Lease:
    """
    A lock that only its holder can renew or release.

    Renew the lease while the work runs: a short timeout then frees the lock
    soon after a killed holder, and a slow holder still keeps it.

    The ownership check and the cache write after it are not atomic. Use a
    lease to prevent duplicate work, not to protect data.
    """

    def __init__(self, lock_key: str, timeout: int = LOCK_TIMEOUT):
        self.lock_key = lock_key
        self.timeout = timeout
        self.token = uuid.uuid4().hex

    def acquire(self) -> bool:
        """
        Returns:
            bool: True if the lock was acquired, False otherwise.
        """
        return cache.add(self.lock_key, self.token, self.timeout)

    def renew(self) -> bool:
        """
        Returns:
            bool: True if the lease was extended, False if this lease no
            longer holds the lock.
        """
        if cache.get(self.lock_key) != self.token:
            return False
        return cache.touch(self.lock_key, self.timeout)

    def release(self) -> None:
        """Delete the lock, unless another lease holds it now."""
        if cache.get(self.lock_key) != self.token:
            return
        cache.delete(self.lock_key)
