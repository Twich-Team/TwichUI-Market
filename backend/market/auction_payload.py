"""Read a snapshot envelope and its records without allocating a JSON DOM."""
from decimal import Decimal
from io import BytesIO
import math

import ijson
from ijson.common import ObjectBuilder

MAX_PAYLOAD = 32 * 1024 * 1024
MAX_VALUE_EVENTS = 1024


class StrictObject(dict):
    def __setitem__(self, key, value):
        if key in self:
            raise ValueError('Duplicate JSON field')
        super().__setitem__(key, value)


def read_value(events, first, *, keep=True):
    """Consume one JSON value. Only record and identity values are materialized."""
    builder = ObjectBuilder(map_type=StrictObject) if keep else None
    event, value = first
    depth = 0
    for index in range(MAX_VALUE_EVENTS):
        if event in ('start_map', 'start_array'):
            depth += 1
        elif event in ('end_map', 'end_array'):
            depth -= 1
        if builder is not None:
            if isinstance(value, Decimal):
                value = float(value)
                if not math.isfinite(value):
                    raise ValueError('Non-finite JSON number')
            builder.event(event, value)
        if depth == 0:
            return builder.value if builder is not None else None
        if index + 1 < MAX_VALUE_EVENTS:
            event, value = next(events)
    raise ValueError('JSON value exceeds field limit')


def read_auctions(body, envelope):
    """Yield complete records; exhaust the iterator to verify the entire envelope."""
    if len(body) > MAX_PAYLOAD:
        raise ValueError('Payload byte bound')
    events = ijson.basic_parse(BytesIO(body))
    seen = set()
    try:
        if next(events) != ('start_map', None):
            raise ValueError('Expected source object')
        for event, key in events:
            if event == 'end_map':
                break
            if event != 'map_key' or key in seen:
                raise ValueError('Invalid source envelope')
            if len(seen) >= MAX_VALUE_EVENTS:
                raise ValueError('Too many source fields')
            seen.add(key)
            first = next(events)
            if key == 'auctions':
                if first != ('start_array', None):
                    raise ValueError('Expected explicit auctions array')
                for item in events:
                    if item[0] == 'end_array':
                        break
                    yield read_value(events, item)
            elif key in ('id', '_links'):
                envelope[key] = read_value(events, first)
            else:
                read_value(events, first, keep=False)
        if next(events, None) is not None:
            raise ValueError('Unexpected trailing JSON')
    except (ijson.JSONError, StopIteration, OverflowError) as error:
        raise ValueError('Malformed auction JSON') from error
    if 'auctions' not in seen:
        raise ValueError('Expected explicit auctions array')
