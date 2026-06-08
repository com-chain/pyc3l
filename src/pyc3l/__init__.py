#

import logging
import time
import codecs
import datetime

## Monkey-patching parsimonious 0.8 to support Python 3.11

import sys
import inspect
import os
import fcntl
import contextlib

# Check if we're running on Python 3.11 or later
if sys.version_info >= (3, 11):
    # Implement a getargspec function using getfullargspec for compatibility
    def getargspec(func):
        full_argspec = inspect.getfullargspec(func)
        args = full_argspec.args
        varargs = full_argspec.varargs
        varkw = full_argspec.varkw
        defaults = full_argspec.defaults
        return inspect.ArgSpec(args, varargs, varkw, defaults)

    # Monkey patch the inspect module
    inspect.getargspec = getargspec

## End of monkey-patching parsimonious


from web3 import Web3
from web3.eth import Eth
import eth_abi

from .wallet import Wallet
from .ApiCommunication import ApiCommunication, ComChainABI
from .ApiHandling import (
    ApiHandling,
    Endpoint,
    APIError,
    APIErrorNoMessage,
)
from .lib.dt import utc_ts_to_dt, utc_ts_to_local_iso, dt_to_local_iso

logger = logging.getLogger(__name__)


NONE = {}

## Nonce confirmation: after sending a transaction we hold the
## per-account lock until geth has acknowledged the transaction (it
## becomes visible in the pool or in a block).  The timeout is
## deliberately generous for a first deployment; the actual wait
## duration is logged on every send so the value can be tuned from
## real data.  See ``doc/admin.org`` task "fix gestion du nonce".
NONCE_CONFIRM_TIMEOUT = 15 * 60  ## seconds
NONCE_POLL_INTERVAL = 2  ## seconds between visibility polls

## Why pin a node (and why a TTL):
##
## geth's ``pending`` nonce is *node-local*: when we send a tx to node
## A, A's pending nonce advances immediately, but the other nodes only
## learn about that tx once it has propagated across the cluster (gossip
## + mempool sync), which is NOT instantaneous.  If a follow-up send for
## the same account hit a *different* node B before propagation, B would
## still report the OLD pending nonce -> we'd reuse a nonce / create a
## gap.  To avoid this we pin the whole serialized chain of sends for an
## account to a single node (stored in the lock file), so every send
## reads a pending nonce that already reflects our previous sends.
##
## The TTL bounds how long that pin stays "sticky".  The lock file's
## mtime is refreshed on every release; while sends keep happening
## (age < TTL) we keep reusing the pinned node -- the burst stays on one
## node, side-stepping cross-node propagation lag entirely.  Once the
## account has been idle for longer than the TTL, any in-flight tx has
## had ample time to propagate to every node, so it is safe to release
## the pin and re-elect a fresh node on the next acquisition (allowing
## normal endpoint rotation, or honoring a newly-forced endpoint).  The
## TTL is therefore a conservative lower bound on "time for a tx to be
## seen cluster-wide"; 5 min is generous on purpose.
NONCE_NODE_PIN_TTL = 5 * 60  ## seconds

## Acquisition of the per-account nonce lock.  We poll the lock
## non-blocking so that contention is observable (logged) and bounded.
## The hard timeout is set ABOVE ``NONCE_CONFIRM_TIMEOUT`` on purpose:
## a *legitimate* holder may hold the lock for up to the confirmation
## timeout while waiting for its own transaction to be acknowledged, so
## we must not preempt it; only a wedged holder should ever trip this.
NONCE_LOCK_POLL_INTERVAL = 0.5  ## seconds between acquisition attempts
NONCE_LOCK_WARN_INTERVAL = 30  ## seconds between "still waiting" warnings
NONCE_LOCK_TIMEOUT = NONCE_CONFIRM_TIMEOUT + 60  ## seconds, hard cap


class NonceLockTimeout(Exception):
    """Could not acquire the per-account nonce lock in time.

    Raised when the lock for an account stays held past
    ``NONCE_LOCK_TIMEOUT`` -- which exceeds the confirmation timeout,
    so a healthy holder never trips it.  Hitting this means the holder
    is wedged; we refuse to send rather than risk a nonce collision.
    """

    def __init__(self, address, waited):
        self.address = address
        self.waited = waited
        super().__init__(
            f"Could not acquire nonce lock for account 0x{address} "
            f"after waiting {waited:.1f}s (holder appears wedged)"
        )


class TransactionUnconfirmed(Exception):
    """A transaction was sent but geth never acknowledged it in time.

    This is explicitly NOT a failure: the transaction may still be
    mined later.  It signals that we could not *confirm* the send
    within ``NONCE_CONFIRM_TIMEOUT``.  Callers MUST NOT blindly
    re-send (that would risk a double-spend); the situation requires
    deliberate handling.
    """

    def __init__(self, tx_hash, nonce, node, waited):
        self.tx_hash = tx_hash
        self.nonce = nonce
        self.node = node
        self.waited = waited
        super().__init__(
            f"Transaction 0x{tx_hash} (nonce {nonce}) not acknowledged "
            f"by {node} after {waited:.1f}s"
        )


def decode_data(abi_types, data):
    unique = False
    if isinstance(abi_types, str):
        unique = True
        abi_types = [abi_types]
    if data.startswith("0x"):
        data = data[2:]

    if len(data) == 0:
        return None

    try:
        data_buffer = bytes.fromhex(data)
    except ValueError:
        raise ValueError("Invalid data provided: not a hex string")

    if len(data_buffer) % 32 != 0:
        raise ValueError("Invalid data provided: data length is not a multiple of 32")

    res = eth_abi.decode(abi_types, data_buffer)
    if unique:
        return res[0]
    return res




class WalletLocked(Exception): pass


class AddressableObject:

    def __init__(self, address):
        self.address = address[2:] \
            if isinstance(address, str) and address.startswith("0x") else \
               address

class AddressableBridgeObject(AddressableObject):

    def __init__(self, address, data=None):
        super().__init__(address)
        if data is not None:
            self._data = data

    def __getattr__(self, label):
        if label.startswith("_"):
            raise AttributeError(label)

        if label in self._data:
            return self._data[label]
        raise AttributeError(label)

class Account(AddressableObject): pass
class Transaction(AddressableBridgeObject): pass
class BCTransaction(AddressableBridgeObject): pass
class Block(AddressableBridgeObject): pass

class Pyc3l:

    def __init__(self, endpoint=None):
        self._endpoint_last_usage = None

        if endpoint:
            logger.info(f"endpoint: {endpoint} (fixed)")
            self._endpoint = Endpoint(endpoint)
            self._endpoint_resolver = None
        else:
            self._endpoint = None
            self._endpoint_resolver = ApiHandling()

    @property
    def endpoints(self):
        if self._endpoint_resolver is not None:
            return self._endpoint_resolver.endpoints
        return [self._endpoint]

    @property
    def endpoint(self):
        if self._endpoint_resolver is not None:
            now = time.time()
            if self._endpoint and now - self._endpoint_last_usage > 2 * 60:
                self._endpoint = None
                logger.info("Re-selection of an endpoint triggered")
            self._endpoint_last_usage = now
            if self._endpoint is None:
                self._endpoint = self._endpoint_resolver.endpoint
                logger.info(f"endpoint: {self._endpoint} (elected)")
        return self._endpoint

    @property
    def ipfs_endpoint(self):
        if self._endpoint_resolver is not None:
            return self._endpoint_resolver.ipfs_endpoint
        return self._endpoint

    @property
    def contract_hex_to_currency(self):
        if not hasattr(self, "_contract_hex_to_currency"):
            res = self.ipfs_endpoint.config.get("list.json")
            _contract_hex_to_currency = {}
            for k, v in res.items():
                currency = self.Currency(v)
                for contract in currency.contracts:
                    contract_key = contract.lower()
                    if contract_key in _contract_hex_to_currency:
                        previous_currency = _contract_hex_to_currency[contract_key]
                        if previous_currency.symbol != currency.symbol:
                            raise Exception(
                                f"Two currencies ({currency.symbol}, {previous_currency.symbol}) "
                                f"share the same contract address: {contract_key}"
                            )
                        else:
                            continue
                    _contract_hex_to_currency[contract_key] = currency
            self._contract_hex_to_currency = _contract_hex_to_currency
        return self._contract_hex_to_currency

    ## Blockchain information

    def getBlockNumber(self):
        return self.endpoint.api.post()

    def getTransactionBlock(self, transaction_hash):
        info = self.getTransactionInfo(transaction_hash)
        return info["transaction"]["blockNumber"]

    def getTransactionInfo(self, transaction_hash):
        data = {"hash": f"0x{transaction_hash}"}

        r = self.endpoint.api.post(data=data)
        ## XXXvlab: seems to need to be parsed twice (confirmed upon
        ## reading the code of the comchain API).
        if isinstance(r, str):
            import json

            r = json.loads(r)
        return r

    def getBlockByNumber(self, nb):
        """Get block info given int nb"""
        try:
            return self.endpoint.block.get(params={"block": f"{hex(nb)}"})
        except APIErrorNoMessage:
            return None

    def getBlockByHash(self, hash):
        """Get block info given it's string hash (with 0x in front)"""
        try:
            return self.endpoint.block.get(params={"hash": hash})
        except APIErrorNoMessage:
            return None

    def getTrInfos(self, address):
        return self.endpoint.api.post(data={"txdata": address})

    def getAccountEthBalance(self, address):
        return self.endpoint.api.post(data={"balance": address})['balance']

    def getAccountTransactions(self, address, count=10, offset=0):
        transactions = self.endpoint.transactions.get(params={
            "addr": f"0x{address}",
            "count": count,
            "offset": offset,
        })
        ## XXXvlab: seems to need to be parsed twice (confirmed upon
        ## reading the code of the comchain API).
        import json
        return [json.loads(r) for r in transactions]

    def read(self, fn, args, abi_return_type="int256"):
        data = {
            "ethCall": {
                "to": fn[0],  ## contract
                "data": fn[1] + "".join(
                    (v[2:] if v.startswith("0x") else v).zfill(64)
                    for v in args
                )
            }
        }
        try:
            result = self.endpoint.api.post(data=data)
        except Exception as e:
            logger.error(
                "Unexpected failure of ethCall " +
                f"contract: 0x{fn[0]}, fn: 0x{fn[1]}, args: {args!r}"
            )
            raise e
        if abi_return_type is None:
            return result
        return decode_data(abi_return_type, result)

    def get_element_in_list(self, map_fn, amount_fn, caller_address,
                            idx, dct, idx_min):
        if idx < idx_min:
            return dct
        data = self.read(map_fn, [caller_address, hex(idx)], None)
        amount = self.read(amount_fn, [caller_address, data]) / 100.0

        address = "0x" + data[-40:]
        dct[address] = amount
        return self.get_element_in_list(
            map_fn, amount_fn,
            caller_address, idx - 1, dct, idx_min
        )

    ## Blockchain transaction

    def send_transaction(
            self,
            fn,
            data,
            account,
            ciphered_message_from="",
            ciphered_message_to="",
    ):
        ## The whole nonce dance is serialized per emitting account and
        ## pinned to a single node, so that geth's ``pending`` nonce
        ## (which already tracks our in-flight transactions) stays a
        ## reliable source of truth.  ``_nonce_lock`` yields a Pyc3l
        ## instance bound to the pinned node; every API call below goes
        ## through it.  We trust the pending nonce verbatim -- no local
        ## arithmetic -- and only release the lock once geth has
        ## acknowledged the transaction.  See ``doc/admin.org``.
        with self._nonce_lock(account.address) as pyc3l:
            tr_infos = pyc3l.getTrInfos(account.address)
            gas_price = int(tr_infos["gasprice"], 0)
            gas_price_gwei = Web3.fromWei(gas_price, "gwei")
            nonce = int(tr_infos["nonce"], 0)
            logger.info(
                f"Gas price: {gas_price!r} wei ({gas_price_gwei} gwei), "
                f"Nonce: {nonce!r} (geth pending, trusted)"
            )
            transaction = {
                "to": fn[0],
                "value": 0,
                "gas": 500_000,
                "gasPrice": gas_price,
                "nonce": nonce,
                "data": fn[1] + data,
                "from": account.address,
            }

            signed = Eth.account.signTransaction(
                transaction, account.privateKey
            )
            str_version = (
                "0x"
                + str(codecs.getencoder("hex_codec")(signed.rawTransaction)[0])[2:-1]
            )
            raw_tx = {"rawtx": str_version}

            if ciphered_message_from != "":
                raw_tx["memo_from"] = ciphered_message_from

            if ciphered_message_to != "":
                raw_tx["memo_to"] = ciphered_message_to

            tx_hash = pyc3l.endpoint.api.post(data=raw_tx)

            pyc3l._await_tx_visible(tx_hash, account.address, nonce)
            return tx_hash

    ## Nonce serialization (per-account lock + node pinning + confirmation)

    def _nonce_lock_path(self, address):
        """Filesystem path of the per-account nonce lock file.

        Lives under ``$XDG_STATE_HOME`` (default ``~/.local/state``),
        next to the endpoints state file, one file per account.
        """
        xdg_state_home = os.environ.get("XDG_STATE_HOME") or os.path.join(
            os.path.expanduser("~"), ".local", "state"
        )
        address = address[2:] if address.startswith("0x") else address
        return os.path.join(
            xdg_state_home, "pyc3l", "nonce-lock", address.lower()
        )

    @contextlib.contextmanager
    def _nonce_lock(self, address):
        """Serialize nonce usage for ``address``, yielding a pinned Pyc3l.

        Key (mutual exclusion) is the account; value (file content) is
        the elected node URL, so that every serialized sender for this
        account talks to the *same* node and sees a consistent
        ``pending`` nonce.  The context manager yields a fresh
        :class:`Pyc3l` bound to that node (``Pyc3l(endpoint=url)`` has
        no resolver, hence no rotation): the caller does the whole
        nonce dance through that pinned instance.

        Node freshness is driven by the lock file's modification time:
        on release we *touch* the file, marking the pin as just-used.
        On acquisition, if the file was touched within
        ``NONCE_NODE_PIN_TTL`` we reuse the node it holds (the pin is
        "warm" -- stickiness across a contention burst); if it is
        older (idle), we elect a fresh node and store it.  Under
        sustained load the file is touched on every release and never
        goes stale, so the node stays pinned for the whole burst; only
        a genuine idle gap triggers re-election.

        ``fcntl.flock`` gives same-host cross-process exclusion and is
        released automatically by the OS if the holder dies.  The file
        is never unlinked, so there is no orphaned-inode race to guard
        against.  Acquisition is polled (not a silent blocking wait) so
        contention is logged and bounded -- see
        :meth:`_acquire_nonce_lock`.
        """
        path = self._nonce_lock_path(address)
        os.makedirs(os.path.dirname(path), exist_ok=True)

        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            self._acquire_nonce_lock(fd, address)
            node_url = self._pinned_node_url(fd)
            try:
                yield Pyc3l(endpoint=node_url)
            finally:
                ## Touch the file: keep the node pin warm for the next
                ## (possibly already-waiting) sender.
                os.utime(fd, None)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    @staticmethod
    def _acquire_nonce_lock(fd, address):
        """Acquire the exclusive lock on ``fd``, with visibility + bound.

        Unlike a bare blocking ``flock(LOCK_EX)`` (which waits silently
        and forever), this polls the lock non-blocking so that:

        - contention is *logged* (INFO on first wait, periodic WARNING
          while still waiting),
        - the time spent waiting is *measured* and logged on success,
        - the wait is *bounded* by ``NONCE_LOCK_TIMEOUT`` -- past which
          we give up with :class:`NonceLockTimeout` rather than block a
          worker on a wedged holder.

        The fast path (uncontended) takes the lock on the first attempt
        and logs nothing.
        """
        t0 = time.time()
        last_warn = t0
        waiting = False
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError):
                ## Lock is held by another sender for this account.
                now = time.time()
                waited = now - t0
                if not waiting:
                    waiting = True
                    logger.info(
                        "nonce-lock: account=0x%s held by another sender, "
                        "waiting...",
                        address,
                    )
                if waited >= NONCE_LOCK_TIMEOUT:
                    logger.warning(
                        "nonce-lock: account=0x%s giving up after "
                        "waited=%.1fs (timeout)",
                        address, waited,
                    )
                    raise NonceLockTimeout(address, waited)
                if now - last_warn >= NONCE_LOCK_WARN_INTERVAL:
                    last_warn = now
                    logger.warning(
                        "nonce-lock: account=0x%s still waiting, "
                        "waited=%.1fs",
                        address, waited,
                    )
                time.sleep(NONCE_LOCK_POLL_INTERVAL)
                continue
            ## Lock acquired.
            if waiting:
                logger.info(
                    "nonce-lock: account=0x%s acquired after waited=%.1fs",
                    address, time.time() - t0,
                )
            return

    def _pinned_node_url(self, fd):
        """Return the node URL to pin for this critical section.

        Reuse the node URL stored in the lock file when the pin is
        still warm (file touched within ``NONCE_NODE_PIN_TTL``);
        otherwise elect a fresh node and persist its URL.  See the
        ``NONCE_NODE_PIN_TTL`` comment for *why* (cross-node
        propagation of geth's node-local pending nonce).

        Consequence: while the pin is warm, the stored node wins even
        over an explicitly-forced endpoint (``Pyc3l(endpoint=...)`` /
        the CLI ``-e`` flag) -- staying on the in-flight node is what
        keeps the pending nonce consistent.  A forced endpoint only
        takes effect once the pin has gone cold (idle > TTL), at which
        point any in-flight tx has propagated cluster-wide and it is
        safe to switch.
        """
        os.lseek(fd, 0, os.SEEK_SET)
        stored = os.read(fd, 4096).decode("utf-8").strip()
        age = time.time() - os.fstat(fd).st_mtime
        if stored and age < NONCE_NODE_PIN_TTL:
            logger.info(
                f"endpoint: {stored} (nonce-pinned, reused, idle {age:.0f}s)"
            )
            return stored

        ## No pin yet, or the pin went stale (idle): elect a fresh node
        ## through the normal rotation and persist its URL.
        node_url = str(self.endpoint)
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, node_url.encode("utf-8"))
        os.fsync(fd)
        reason = "stale" if stored else "new"
        logger.info(f"endpoint: {node_url} (nonce-pinned, elected, {reason})")
        return node_url

    def _await_tx_visible(self, tx_hash, address, nonce):
        """Block until geth acknowledges ``tx_hash`` (pool or block).

        Polls the pinned node until the transaction becomes visible by
        hash, or until ``NONCE_CONFIRM_TIMEOUT`` elapses.  The wait
        duration is logged on *both* outcomes so the timeout can be
        tuned from real data.  On timeout raises
        :class:`TransactionUnconfirmed` (an explicit "unknown", NOT a
        failure).
        """
        bare_hash = tx_hash[2:] if tx_hash.startswith("0x") else tx_hash
        node = str(self.endpoint)
        t0 = time.time()
        polls = 0
        while True:
            polls += 1
            if self._tx_is_visible(bare_hash):
                waited = time.time() - t0
                logger.info(
                    "nonce-confirm: account=0x%s nonce=%d node=%s "
                    "hash=0x%s waited=%.3fs polls=%d outcome=confirmed",
                    address, nonce, node, bare_hash, waited, polls,
                )
                return
            waited = time.time() - t0
            if waited >= NONCE_CONFIRM_TIMEOUT:
                logger.warning(
                    "nonce-confirm: account=0x%s nonce=%d node=%s "
                    "hash=0x%s waited=%.3fs polls=%d outcome=unconfirmed",
                    address, nonce, node, bare_hash, waited, polls,
                )
                raise TransactionUnconfirmed(bare_hash, nonce, node, waited)
            time.sleep(NONCE_POLL_INTERVAL)

    def _tx_is_visible(self, bare_hash):
        """True if geth knows ``bare_hash`` (in the pool or in a block).

        An unknown transaction makes the API answer with an empty
        error, surfaced as :class:`APIErrorNoMessage`; we treat that
        as "not visible yet".  Any other API error is a real problem
        and propagates.
        """
        try:
            self.getTransactionInfo(bare_hash)
            return True
        except APIErrorNoMessage:
            return False

    ## Sub-objects

    def Currency(pyc3l_instance, name):
        class Pyc3lCurrency(ApiCommunication):

            def Account(pyc3l_currency, address):

                class Pyc3lCurrencyAccount(Account):

                    def __getattr__(self, label):
                        label = label[0].upper() + label[1:]
                        if label.startswith("getAccount"):
                            method = getattr(pyc3l_currency, label, NONE)
                            if method is not NONE:
                                return lambda: method(self.address)
                        method = getattr(pyc3l_currency, f"getAccount{label}", NONE)
                        if method is NONE:
                            method = getattr(pyc3l_instance, f"getAccount{label}", NONE)
                        if method is not NONE:
                            return method(self.address)
                        if label.endswith("s"):
                            method = getattr(pyc3l_currency, f"get{label[:-1]}List", NONE)
                            if method is not NONE:
                                return method(self.address)
                        raise AttributeError(label)

                return Pyc3lCurrencyAccount(address)

            @property
            def symbol(self):
                return self.metadata["server"]["currencies"]["CUR"]

            @property
            def name(self):
                return name

        return Pyc3lCurrency(name, pyc3l_instance)

    @property
    def Account(pyc3l_instance):

        class Pyc3lAccount(Account):

            @property
            def transactions(self):
                batch_size = 15
                offset = 0
                while True:
                    txs = pyc3l_instance.getAccountTransactions(self.address, count=batch_size, offset=offset)
                    if not txs:
                        break
                    for tx in txs:
                        yield pyc3l_instance.Transaction(tx["hash"], data=tx)
                    offset += batch_size

        return Pyc3lAccount


    @property
    def Wallet(pyc3l_instance):

        class Pyc3lWallet(Wallet):

            @property
            def currency(self):
                return pyc3l_instance.Currency(self._wallet["server"]["name"])

            @property
            def account(self):
                return self.currency.Account(self.address)

            def __getattr__(self, label):
                method = getattr(self.account, label, NONE)
                if method is not NONE:
                    return method
                if label.startswith("transfer") or label in ["lockUnlockAccount", "pledge",
                                                             "delegate", "transferOnBehalfOf",
                                                             "enable", "disable"]:
                    if not self._account:
                        raise WalletLocked("Wallet is required to be unlocked")
                    method = getattr(self.currency, label, NONE)
                    if method is not NONE:
                        return lambda *args, **kwargs: method(self._account, *args, **kwargs)
                raise AttributeError(label)

        return Pyc3lWallet

    def Transaction(pyc3l_instance, *args, **kwargs):

        class Pyc3lTransaction(Transaction):

            @property
            def data(self):
                if not hasattr(self, "_data"):
                    self._data = pyc3l_instance.getTransactionInfo(self.address)
                return self._data

            @property
            def is_cc_transaction(self):
                return "status" in self.data

            @property
            def bc_tx_data(self):
                if "transaction" not in self.data:
                    ## we don't have the bc transaction info
                    self.data["transaction"] = pyc3l_instance.getTransactionInfo(self.address)["transaction"]
                return self.data["transaction"]

            @property
            def input_hex(self):
                return self.data["transaction"]["input"]

            @property
            def received_at(self):
                if not self.is_cc_transaction:
                    return False
                res = int(self.data["time"])
                return utc_ts_to_dt(res)

            @property
            def currency(self):
                if "transaction" not in self.data and self.data.get("currency") is not None:
                    return pyc3l_instance.Currency(self.data["currency"])
                contract = self.bc_tx_data["to"].lower()
                return pyc3l_instance.contract_hex_to_currency.get(contract)

            @property
            def block(self):
                if self.data["block"] is None:
                    return None
                return pyc3l_instance.BlockByNumber(int(self.data["block"]))

            @property
            def pending(self):
                if not self.is_cc_transaction:
                    return False
                if self.block is None:
                    assert self.data["status"] == 1
                else:
                    assert self.data["status"] == 0
                return self.block is None

            @property
            def bc_tx(self):
                if "transaction" not in self.data:
                    full_tx = pyc3l_instance.getTransactionInfo(self.address)
                    if full_tx is None:
                        raise Exception(f"Unexpected error: couldn't re-request transaction info of {self.address}")
                    return pyc3l_instance.BCTransaction(
                        self.address,
                        data=full_tx["transaction"]
                    )
                return pyc3l_instance.BCTransaction(
                    self.address,
                    data=self.data["transaction"]
                )

            @property
            def time(self):
                ts = self.time_ts
                if ts is None:
                    return None
                return utc_ts_to_dt(ts)

            @property
            def time_ts(self):
                if "time" in self.data:
                    return int(self.data["time"])
                return None

            @property
            def type(self):
                return self.data["type"].lower()

            @property
            def time_iso(self):
                dt = self.time
                if dt is None:
                    return None
                return dt_to_local_iso(dt)

        return Pyc3lTransaction(*args, **kwargs)

    def BCTransaction(pyc3l_instance, *args, **kwargs):

        class Pyc3lBCTransaction(Transaction):

            @property
            def data(self):
                if not hasattr(self, "_data"):
                    raise NotImplementedError("Not implemented")
                return self._data

            @property
            def bc_tx_data(self):
                return self.data

            @property
            def block(self):
                return self.data["blockNumber"]

            @property
            def full_tx(self):
                try:
                    return pyc3l_instance.Transaction(
                        self.data["hash"],
                        data=pyc3l_instance.getTransactionInfo(self.address))
                except APIErrorNoMessage:
                    return None

            @property
            def currency(self):
                contract = self.data["to"]
                if contract is None:
                    return None
                contract = contract.lower()
                return pyc3l_instance.contract_hex_to_currency.get(contract)

            @property
            def input_hex(self):
                return self.data["input"]

            @property
            def fn(self):
                return self.input_hex[2:10]

            @property
            def gas_limit(self):
                return int(self.data["gas"], 16)

            @property
            def gas_price(self):
                return int(self.data["gasPrice"], 16)

            @property
            def gas_price_wei(self):
                return self.gas_price

            @property
            def gas_price_gwei(self):
                return Web3.fromWei(self.gas_price, 'gwei')

            @property
            def limit_cost_wei(self):
                return self.cost_gas * self.gas_price

            @property
            def limit_cost_eth(self):
                return Web3.fromWei(self.cost_wei, 'ether')

            @property
            def limit_cost_gwei(self):
                return Web3.fromWei(self.cost_wei, 'gwei')

            @property
            def block(self):
                return pyc3l_instance.getBlockByHash(self.data["blockHash"])

            @property
            def abi_fn(self):
                bc_tx_data = self.data
                if bc_tx_data["to"] is None:
                    return ("" , "loadContract")
                abi_fn_hex = bc_tx_data["input"][2:10]
                if not self.currency:
                    abi_rev_fns = ComChainABI._rev_transaction_functions
                    return (
                        f"[{bc_tx_data['to'][2:8]}‥]",
                        abi_rev_fns.get(abi_fn_hex, f'[{abi_fn_hex}‥]')
                    )
                abi_rev_fns =  self.currency.comchain.abi_rev_transaction_functions
                key = (bc_tx_data["to"][2:].lower(), abi_fn_hex)
                if key not in abi_rev_fns:
                    abi_rev_fns = ComChainABI._rev_transaction_functions
                    return (
                        f"<{bc_tx_data['to'][2:8]}‥>",
                        abi_rev_fns.get(abi_fn_hex, abi_fn_hex)
                    )
                contract_idx = [c.lower() for c in self.currency.contracts].index(
                    bc_tx_data["to"]
                )
                assert contract_idx is not None
                return (
                    f"{self.currency.symbol}-{contract_idx + 1}",
                    abi_rev_fns[key]
                )


        return Pyc3lBCTransaction(*args, **kwargs)

    def Block(pyc3l_instance, address):

        class Pyc3lBlock(Block):

            @property
            def data(self):
                if not hasattr(self, "_data"):
                    self._data = pyc3l_instance.getBlockInfo(self.address)
                return self._data

            @property
            def number(self):
                return int(self.number_hex, 16)

            @property
            def number_hex(self):
                return self.data["number"]

            @property
            def collated_ts(self):
                return int(self.data["timestamp"], 16)

            @property
            def collated_dt(self):
                return utc_ts_to_dt(self.collated_ts)

            @property
            def collated_iso(self):
                return utc_ts_to_local_iso(self.collated_ts)

            @property
            def next(self):
                return pyc3l_instance.BlockByNumber(self.number + 1)

            @property
            def prev(self):
                if self.number == 0:
                    return None
                return pyc3l_instance.BlockByNumber(self.number - 1)

            @property
            def bc_txs(self):
                return [
                    pyc3l_instance.BCTransaction(tx["hash"], data=tx) for tx in self.data['transactions']
                ]

        return Pyc3lBlock(address)

    def BlockByNumber(self, nb):
        block = self.Block(None)
        data = self.getBlockByNumber(nb)
        if data is None:
            data = {"number": hex(nb), "hash": "0x0"}
        block._data = data
        block.address = block._data["hash"]
        return block
