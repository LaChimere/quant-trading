"""A simulated canceller behind the `Canceller` port (design sections 4.4 and 11).

It lists and cancels the open orders of the simulated IB's state file, the
one the simulated broker and the simulated submitter use. What becomes of a
cancel is scripted in that file, so a test can prepare an order that IB no
longer takes back. All values are invented.
"""

from dataclasses import replace
lazy from pathlib import Path

from quant_trading.broker.port import (
    MAX_CANCELS_PER_CONNECTION,
    BrokerError,
    ListedOrder,
)
from tests.simulation.broker import CANCEL, CONNECT, LIST_ORDERS, load, save
lazy from tests.simulation.broker import SimulatedIb

TAKE_BACK = 'take_back'
"""IB cancels the order: it leaves the open list and is completed as `Cancelled`."""
TOO_LATE = 'too_late'
"""IB keeps the order as it is, as after an exchange's cutoff for the auction."""
PENDING = 'pending'
"""IB keeps the order listed as `PendingCancel`."""
ANSWERS = frozenset({TAKE_BACK, TOO_LATE, PENDING})


class SimulatedCanceller:
    """The `Canceller` port over the simulated IB's state file."""

    def __init__(self, path: Path, account: str, *, client_id: int) -> None:
        """Remember the state file, the account and the client id to connect under."""
        self._path = path
        self._account = account
        self._client_id = client_id
        self._connected = False
        self._listed: list[ListedOrder] = []
        self._cancels = 0

    def _state(self, call: str) -> SimulatedIb:
        """Load the state for one call, failing as the real canceller fails."""
        if call != CONNECT and not self._connected:
            message = f'not connected to IB; cannot read {call}'
            raise BrokerError(message)
        state = load(self._path)
        if call in state.failing:
            message = f'IB did not answer the request for {call} in time'
            raise BrokerError(message)
        return state

    def connect(self) -> None:
        """Connect, and refuse unless the simulated IB manages exactly the account."""
        if self._connected:
            message = 'already connected to IB'
            raise BrokerError(message)
        if self._client_id == 0:
            message = 'the client id must not be 0'
            raise BrokerError(message)
        managed = self._state(CONNECT).managed_accounts
        if managed != [self._account]:
            message = (
                f'IB manages {len(managed)} account(s) and they are not exactly '
                'the configured one'
            )
            raise BrokerError(message)
        self._connected = True

    def disconnect(self) -> None:
        """Close the connection; does nothing when there is none."""
        self._connected = False
        self._listed = []
        self._cancels = 0

    def listed_orders(self) -> list[ListedOrder]:
        """Return every open order of the state file, of every client."""
        if self._cancels:
            message = (
                'a cancel was sent on this connection; the open orders can '
                'be read again only on a new one'
            )
            raise BrokerError(message)
        self._listed = []
        orders = self._state(LIST_ORDERS).open_orders
        self._listed = [
            ListedOrder(
                order.order_ref,
                order.perm_id or None,
                order.order_id or None,
                order.client_id or None,
                order.status,
            )
            for order in orders
        ]
        return list(self._listed)

    def cancel(self, order: ListedOrder) -> None:
        """Take a cancel for one order of the last list, as the script says."""
        state = self._state(CANCEL)
        if order.order_id is None or order.client_id != self._client_id:
            message = (
                'an order can be cancelled only under the client id it was '
                'placed with, by its order id'
            )
            raise BrokerError(message)
        # The whole record must be the listed one, as with the real canceller.
        if order not in self._listed:
            message = 'the order to cancel was not in the last list of open orders'
            raise BrokerError(message)
        if self._cancels >= MAX_CANCELS_PER_CONNECTION:
            message = (
                f'{MAX_CANCELS_PER_CONNECTION} cancels were sent on this '
                'connection; the rest need a new one'
            )
            raise BrokerError(message)
        answer = state.cancellations.get(order.order_ref, TAKE_BACK)
        if answer not in ANSWERS:
            message = f'{answer!r} is not an answer of the simulated canceller'
            raise ValueError(message)
        self._cancels += 1
        state.cancels_received.append(order.order_ref)
        for held in list(state.open_orders):
            if (held.order_ref, held.client_id, held.order_id) != (
                order.order_ref,
                order.client_id,
                order.order_id,
            ):
                continue
            # An order that left the list between the two calls is simply not there.
            index = state.open_orders.index(held)
            if answer == TAKE_BACK:
                del state.open_orders[index]
                state.completed_orders.append(replace(held, status='Cancelled'))
            elif answer == PENDING:
                state.open_orders[index] = replace(held, status='PendingCancel')
        save(state, self._path)
