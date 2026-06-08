"""Tests for nonce management in ``send_transaction``.

These tests exercise the per-account critical section that replaced
the old ``update_nonce`` heuristic: it must trust geth's ``pending``
nonce verbatim, serialize concurrent senders, pin the node across the
serialized chain, drop the pin when idle, confirm the transaction by
hash, and raise an explicit ``TransactionUnconfirmed`` on timeout.

The network and signing layers are stubbed so the logic under test is
the lock / nonce / confirmation flow, not web3 or HTTP.  A single fake
node is shared by URL, so node-pinning (read the node back from the
lock file and rebuild an ``Endpoint``) routes to the same fake.
"""

import os
import time
import tempfile
import threading
import unittest

import pyc3l
from pyc3l import Pyc3l, TransactionUnconfirmed, NonceLockTimeout
from pyc3l.ApiHandling import APIErrorNoMessage


FAKE_NODE = "https://node-test.example.org"
FAKE_ACCOUNT = "0x89D73145d78C07da5911fC2055657Da12fa0b9Ad"


class FakeSigned:
    """Stand-in for ``Eth.account.signTransaction``'s return value."""

    rawTransaction = b"\xde\xad\xbe\xef"


class FakeAccount:
    address = FAKE_ACCOUNT
    privateKey = b"\x00" * 32


class FakeApi:
    """Stable ``.api`` object: records rawtx broadcasts, serves txdata."""

    def __init__(self, behaviour):
        self._b = behaviour

    def post(self, data=None):
        if data and "rawtx" in data:
            return self._b.broadcast()
        ## txdata (nonce / gasprice) request.
        return {
            "nonce": hex(self._b.pending_nonce()),
            "gasprice": "0x3b9aca00",
        }


class FakeEndpoint:
    """Minimal Endpoint replacement.

    Shares a single ``behaviour`` per URL via the class registry, so a
    node read back from the lock file (``Endpoint(stored_url)``) routes
    to the same behaviour as the originally-elected node.
    """

    registry = {}

    def __init__(self, url):
        self._url = url
        self.behaviour = FakeEndpoint.registry[url]
        self.api = FakeApi(self.behaviour)

    def __str__(self):
        return self._url


class NodeBehaviour:
    """In-memory geth-like node behaviour for one URL."""

    def __init__(self, start_nonce=0, visible_after=0):
        self._nonce = start_nonce
        self.visible_after = visible_after
        self.sent = []
        self.poll_calls = 0
        self.lock = threading.Lock()
        self.in_section = 0
        self.max_in_section = 0
        self.broadcast_delay = 0.0

    def pending_nonce(self):
        return self._nonce

    def broadcast(self):
        with self.lock:
            self.in_section += 1
            self.max_in_section = max(self.max_in_section, self.in_section)
        if self.broadcast_delay:
            time.sleep(self.broadcast_delay)
        with self.lock:
            self.sent.append(self._nonce)
            self._nonce += 1  ## geth promoteTx: pending nonce advances
            self.in_section -= 1
        return "abc123"  ## fake tx hash (bare)

    def tx_info(self, tx_hash):
        self.poll_calls += 1
        if self.poll_calls <= self.visible_after:
            raise APIErrorNoMessage("not visible yet")
        return {"transaction": {"blockNumber": "0x1"}}


class NonceTestBase(unittest.TestCase):

    def setUp(self):
        ## Isolate lock files into a throwaway state dir.
        self._tmp = tempfile.TemporaryDirectory()
        self._prev_xdg = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = self._tmp.name

        ## Stub signing (no eth_account / web3 keys).  Record the nonce
        ## actually placed into the transaction.
        self._prev_sign = pyc3l.Eth.account.signTransaction
        self.signed_nonces = []

        def fake_sign(transaction, private_key):
            self.signed_nonces.append(transaction["nonce"])
            return FakeSigned()

        pyc3l.Eth.account.signTransaction = fake_sign

        ## Swap Endpoint for our fake across the module.
        self._prev_endpoint_cls = pyc3l.Endpoint
        pyc3l.Endpoint = FakeEndpoint
        FakeEndpoint.registry = {}

        ## Route every Pyc3l instance's API calls (outer AND the pinned
        ## instance built inside _nonce_lock) to the fake node bound to
        ## its endpoint URL.  Patched at the class level so the
        ## freshly-constructed pinned Pyc3l is covered too.
        self._prev_get_tx_info = Pyc3l.getTransactionInfo
        self._prev_get_tr_infos = Pyc3l.getTrInfos

        def getTransactionInfo(inner, tx_hash):
            return FakeEndpoint.registry[str(inner.endpoint)].tx_info(tx_hash)

        def getTrInfos(inner, address):
            b = FakeEndpoint.registry[str(inner.endpoint)]
            return {"nonce": hex(b.pending_nonce()), "gasprice": "0x3b9aca00"}

        Pyc3l.getTransactionInfo = getTransactionInfo
        Pyc3l.getTrInfos = getTrInfos

        ## Speed up polling everywhere.
        self._prev_interval = pyc3l.NONCE_POLL_INTERVAL
        pyc3l.NONCE_POLL_INTERVAL = 0.01

    def tearDown(self):
        pyc3l.Eth.account.signTransaction = self._prev_sign
        pyc3l.Endpoint = self._prev_endpoint_cls
        Pyc3l.getTransactionInfo = self._prev_get_tx_info
        Pyc3l.getTrInfos = self._prev_get_tr_infos
        pyc3l.NONCE_POLL_INTERVAL = self._prev_interval
        if self._prev_xdg is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self._prev_xdg
        self._tmp.cleanup()

    def make_node(self, **kwargs):
        b = NodeBehaviour(**kwargs)
        FakeEndpoint.registry[FAKE_NODE] = b
        return b

    def make_pyc3l(self, behaviour):
        ## __init__ runs after setUp swapped Endpoint, so _endpoint is
        ## already a FakeEndpoint bound to the registered behaviour.
        return Pyc3l(endpoint=FAKE_NODE)


class TestTrustPendingNonce(NonceTestBase):

    def test_uses_geth_pending_nonce_verbatim(self):
        b = self.make_node(start_nonce=1777)
        p = self.make_pyc3l(b)

        tx_hash = p.send_transaction(("0xc", "0xf"), "", FakeAccount())

        self.assertEqual(tx_hash, "abc123")
        ## No offset: the exact geth pending nonce is used.
        self.assertEqual(b.sent, [1777])
        self.assertEqual(self.signed_nonces, [1777])

    def test_no_gap_on_two_sequential_sends(self):
        b = self.make_node(start_nonce=100)
        p = self.make_pyc3l(b)

        p.send_transaction(("0xc", "0xf"), "", FakeAccount())
        p.send_transaction(("0xc", "0xf"), "", FakeAccount())

        ## Consecutive nonces, no gap (100, 101) and no reuse.
        self.assertEqual(b.sent, [100, 101])


class TestConfirmation(NonceTestBase):

    def test_waits_until_visible(self):
        b = self.make_node(start_nonce=5, visible_after=2)
        p = self.make_pyc3l(b)
        tx_hash = p.send_transaction(("0xc", "0xf"), "", FakeAccount())
        self.assertEqual(tx_hash, "abc123")
        self.assertGreaterEqual(b.poll_calls, 3)

    def test_timeout_raises_transaction_unconfirmed(self):
        b = self.make_node(start_nonce=5, visible_after=10**9)
        p = self.make_pyc3l(b)
        prev_to = pyc3l.NONCE_CONFIRM_TIMEOUT
        pyc3l.NONCE_CONFIRM_TIMEOUT = 0.05
        try:
            with self.assertRaises(TransactionUnconfirmed) as ctx:
                p.send_transaction(("0xc", "0xf"), "", FakeAccount())
        finally:
            pyc3l.NONCE_CONFIRM_TIMEOUT = prev_to

        e = ctx.exception
        self.assertEqual(e.nonce, 5)
        self.assertEqual(e.tx_hash, "abc123")
        self.assertGreater(e.waited, 0)
        ## The transaction WAS broadcast; only confirmation timed out.
        self.assertEqual(b.sent, [5])


class TestNodePinningAndLockFile(NonceTestBase):

    def test_lock_file_stores_node_and_persists(self):
        b = self.make_node(start_nonce=7)
        p = self.make_pyc3l(b)
        lock_path = p._nonce_lock_path(FAKE_ACCOUNT)  # noqa: SLF001

        ## Observe the lock-file content while inside the section: the
        ## pinned node URL must already be persisted before the tx is
        ## broadcast/confirmed.
        seen = {}
        orig_broadcast = b.broadcast

        def broadcast():
            with open(lock_path) as f:
                seen["file_node"] = f.read().strip()
            return orig_broadcast()

        b.broadcast = broadcast

        p.send_transaction(("0xc", "0xf"), "", FakeAccount())

        ## During the section: node persisted in the lock file.
        self.assertEqual(seen["file_node"], FAKE_NODE)
        ## After the section: the file persists with the node, freshly
        ## touched, so the next sender reuses it.
        self.assertTrue(os.path.exists(lock_path))
        with open(lock_path) as f:
            self.assertEqual(f.read().strip(), FAKE_NODE)
        self.assertLess(time.time() - os.path.getmtime(lock_path), 5)

    def test_yields_pyc3l_pinned_to_the_node(self):
        b = self.make_node(start_nonce=7)
        p = self.make_pyc3l(b)

        with p._nonce_lock(FAKE_ACCOUNT) as pinned:  # noqa: SLF001
            ## The yielded value is a distinct, fixed-endpoint Pyc3l.
            self.assertIsInstance(pinned, Pyc3l)
            self.assertIsNot(pinned, p)
            self.assertEqual(str(pinned.endpoint), FAKE_NODE)
            ## Fixed endpoint => no resolver => no rotation.
            self.assertIsNone(pinned._endpoint_resolver)  # noqa: SLF001

    def test_warm_pin_is_reused_stale_pin_is_reelected(self):
        b = self.make_node(start_nonce=7)
        p = self.make_pyc3l(b)
        lock_path = p._nonce_lock_path(FAKE_ACCOUNT)  # noqa: SLF001

        ## First send creates and pins the node.
        p.send_transaction(("0xc", "0xf"), "", FakeAccount())
        self.assertEqual(b.sent, [7])

        ## Warm pin: a second send within the TTL reuses the same file
        ## (node unchanged, file still present).
        p.send_transaction(("0xc", "0xf"), "", FakeAccount())
        self.assertTrue(os.path.exists(lock_path))
        with open(lock_path) as f:
            self.assertEqual(f.read().strip(), FAKE_NODE)

        ## Force the pin stale by ageing the file past the TTL.
        old = time.time() - (pyc3l.NONCE_NODE_PIN_TTL + 10)
        os.utime(lock_path, (old, old))

        ## A stale pin triggers re-election.  Make the outer instance
        ## elect a different node URL on the next (cold) election.
        other_url = "https://node-other.example.org"
        FakeEndpoint.registry[other_url] = b  ## same behaviour
        p._endpoint = FakeEndpoint(other_url)  # noqa: SLF001

        p.send_transaction(("0xc", "0xf"), "", FakeAccount())

        ## Re-election wrote the new node into the (persisted) file.
        with open(lock_path) as f:
            self.assertEqual(f.read().strip(), other_url)

    def test_forced_endpoint_ignored_while_warm_honored_when_cold(self):
        """A forced endpoint (CLI ``-e`` / ``Pyc3l(endpoint=...)``) must
        lose to a *warm* pin (stickiness keeps the burst on the
        in-flight node) but win once the pin has gone *cold*.

        This is the exact scenario of forcing ``-e node-001`` while the
        lock is still warm-pinned to ``node-002``.
        """
        node_002 = FAKE_NODE
        node_001 = "https://node-001.example.org"

        b = self.make_node(start_nonce=7)            ## registers node-002
        FakeEndpoint.registry[node_001] = b          ## node-001 -> same behaviour

        lock_path = self.make_pyc3l(b)._nonce_lock_path(  # noqa: SLF001
            FAKE_ACCOUNT
        )

        ## Pre-pin the lock file to node-002, freshly touched (warm).
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        with open(lock_path, "w") as f:
            f.write(node_002)
        now = time.time()
        os.utime(lock_path, (now, now))

        ## A Pyc3l forced to node-001 (the -e case).
        forced = Pyc3l(endpoint=node_001)
        forced.getTransactionInfo = b.tx_info
        self.assertEqual(str(forced.endpoint), node_001)

        ## WARM: the forced endpoint is IGNORED; the warm pin wins.
        forced.send_transaction(("0xc", "0xf"), "", FakeAccount())
        with open(lock_path) as f:
            self.assertEqual(f.read().strip(), node_002)

        ## Now age the lock past the TTL -> COLD.
        old = time.time() - (pyc3l.NONCE_NODE_PIN_TTL + 10)
        os.utime(lock_path, (old, old))

        ## COLD: the forced endpoint now WINS and is persisted.
        forced.send_transaction(("0xc", "0xf"), "", FakeAccount())
        with open(lock_path) as f:
            self.assertEqual(f.read().strip(), node_001)


class TestMutualExclusion(NonceTestBase):
    def test_concurrent_senders_do_not_collide(self):
        """Two independent Pyc3l instances (≈ two processes) contending
        on the same account must serialize via the shared lock file:
        distinct consecutive nonces, never overlapping sections.
        """
        b = self.make_node(start_nonce=200)
        b.broadcast_delay = 0.02  ## widen the critical-section window
        p1 = self.make_pyc3l(b)
        p2 = self.make_pyc3l(b)

        threads = [
            threading.Thread(
                target=lambda p=p: p.send_transaction(
                    ("0xc", "0xf"), "", FakeAccount()
                )
            )
            for p in (p1, p2)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        ## Never two senders broadcasting at once.
        self.assertEqual(b.max_in_section, 1)
        ## Two distinct consecutive nonces, no collision.
        self.assertEqual(sorted(b.sent), [200, 201])


class TestLockWaitVisibility(NonceTestBase):
    def _hold_lock(self, address):
        """Open the lock file and hold flock LOCK_EX, returning the fd.

        Does not create or touch a node behaviour, so an
        already-registered node stays intact.
        """
        import fcntl

        xdg = os.environ["XDG_STATE_HOME"]
        bare = address[2:] if address.startswith("0x") else address
        path = os.path.join(xdg, "pyc3l", "nonce-lock", bare.lower())
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd

    def test_logs_wait_and_acquires_after_release(self):
        b = self.make_node(start_nonce=9)
        p = self.make_pyc3l(b)

        ## Hold the lock from "another sender", release it shortly after.
        held_fd = self._hold_lock(FAKE_ACCOUNT)

        def release_soon():
            time.sleep(0.15)
            import fcntl

            fcntl.flock(held_fd, fcntl.LOCK_UN)
            os.close(held_fd)

        releaser = threading.Thread(target=release_soon)

        ## Speed up the acquisition poll.
        prev = pyc3l.NONCE_LOCK_POLL_INTERVAL
        pyc3l.NONCE_LOCK_POLL_INTERVAL = 0.02
        try:
            releaser.start()
            with self.assertLogs("pyc3l", level="INFO") as cm:
                t0 = time.time()
                p.send_transaction(("0xc", "0xf"), "", FakeAccount())
                waited = time.time() - t0
            releaser.join()
        finally:
            pyc3l.NONCE_LOCK_POLL_INTERVAL = prev

        ## We blocked until the holder released (~0.15s).
        self.assertGreaterEqual(waited, 0.1)
        ## The wait was logged (start + acquired-after).
        logs = "\n".join(cm.output)
        self.assertIn("held by another sender, waiting", logs)
        self.assertIn("acquired after waited=", logs)
        ## And the send still went through with the trusted nonce.
        self.assertEqual(b.sent, [9])

    def test_timeout_raises_nonce_lock_timeout(self):
        b = self.make_node(start_nonce=9)
        p = self.make_pyc3l(b)

        ## Hold the lock for the whole test; never release.
        held_fd = self._hold_lock(FAKE_ACCOUNT)

        prev_to = pyc3l.NONCE_LOCK_TIMEOUT
        prev_iv = pyc3l.NONCE_LOCK_POLL_INTERVAL
        pyc3l.NONCE_LOCK_TIMEOUT = 0.1
        pyc3l.NONCE_LOCK_POLL_INTERVAL = 0.02
        try:
            with self.assertRaises(NonceLockTimeout) as ctx:
                p.send_transaction(("0xc", "0xf"), "", FakeAccount())
        finally:
            pyc3l.NONCE_LOCK_TIMEOUT = prev_to
            pyc3l.NONCE_LOCK_POLL_INTERVAL = prev_iv
            import fcntl

            fcntl.flock(held_fd, fcntl.LOCK_UN)
            os.close(held_fd)

        e = ctx.exception
        self.assertEqual(e.address, FAKE_ACCOUNT)
        self.assertGreaterEqual(e.waited, 0.1)
        ## Nothing was broadcast: we never entered the critical section.
        self.assertEqual(b.sent, [])


if __name__ == "__main__":
    unittest.main()
