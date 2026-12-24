"""Import the structured rate card embedded in LiveKit's public pricing page."""

from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any
from urllib.request import Request, urlopen

PRICING_URL = 'https://livekit.com/pricing/inference'


def page_data(html: str) -> dict[str, Any]:
    """Read the server-rendered JSON, failing rather than importing a partial table."""
    chunks: list[str] = []
    for match in re.finditer(r'self\.__next_f\.push\((.*?)\)</script>', html):
        part = json.loads(match[1])
        if len(part) > 1 and isinstance(part[1], str):
            chunks.append(part[1])
    payload = ''.join(chunks)
    start = payload.index('{"llmModels":')
    data, _ = json.JSONDecoder().raw_decode(payload[start:])
    for kind in ('llm', 'stt', 'tts'):
        if not data.get(kind + 'Models'):
            raise ValueError(f'LiveKit page has no {kind} rows')
    return data


def _rates(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for row in rows:
        expected = {'minute_usage': ('minute', 1), 'character_usage': ('characters', 1_000_000)}.get(
            row['metric'], ('tokens', 1_000_000)
        )
        if row['unit'] != {'currency': 'usd', 'measure': expected[0], 'per': expected[1]}:
            raise ValueError(f'Unexpected LiveKit billing unit: {row["unit"]}')
    return [
        {
            'metric': row['metric'],
            'unit': row['unit'],
            **{tier: row['unit_price'][tier]['amount'] for tier in ('build', 'ship', 'scale')},
        }
        for row in rows
    ]


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def past_promotions(previous_row: dict[str, Any] | None, now: datetime) -> list[dict[str, Any]]:
    """Promotion windows that have ended, carried forward from the previous snapshot.

    LiveKit drops a promotion from its page once it ends, but usage dated inside the window was
    billed at the promotional rate, so the window must survive refreshes for historical pricing.
    """
    if not previous_row:
        return []
    windows = list(previous_row.get('past_promotions', []))
    promo = previous_row.get('promotion')
    if promo and _instant(promo['ends_at']) <= now:
        windows.append({'starts_at': promo['starts_at'], 'ends_at': promo['ends_at'], 'rates': previous_row['rates']})
    unique = {(w['starts_at'], w['ends_at']): w for w in windows}
    return [unique[key] for key in sorted(unique)]


def _keep_past_promotions(
    row: dict[str, Any],
    comments: list[str],
    previous_row: dict[str, Any] | None,
    live: list[dict[str, Any]],
    now: datetime,
) -> None:
    current = (live[0]['starts_at'], live[0]['ends_at']) if live else None
    for window in past_promotions(previous_row, now):
        if (window['starts_at'], window['ends_at']) == current:
            continue
        row.setdefault('past_promotions', []).append(window)
        comments.append(
            f'Past promotion from {window["starts_at"]} until {window["ends_at"]}; usage in that '
            'window is priced at its promotional rate.'
        )


def normalize(
    data: dict[str, Any], previous: dict[str, Any], checked: date, now: datetime | None = None
) -> dict[str, Any]:
    """Keep every visible serving-provider row and preserve reviewed lookup aliases.

    ``now`` is the refresh instant used to classify promotions; it defaults to the start of
    ``checked`` in UTC.
    """
    now = now or datetime.combine(checked, time(), tzinfo=timezone.utc)
    previous_rows = {e['model_id']: e for rows in previous.get('inference', {}).values() for e in rows}
    inference: dict[str, list[dict[str, Any]]] = {}
    for kind in ('stt', 'tts', 'llm', 'decision'):
        inference[kind] = []
        seen: set[str] = set()
        # Decision models (turn and tool decisions) arrive in the LLM table flagged
        # is_decision_model. They bill input tokens like an LLM but are a separate product, so they
        # get their own kind and their own docs category.
        source_rows = data['llmModels'] if kind == 'decision' else data[kind + 'Models']
        for entry in source_rows:
            if entry.get('is_sunset') or entry.get('is_unlisted'):
                continue
            if kind in ('llm', 'decision') and bool(entry.get('is_decision_model')) != (kind == 'decision'):
                continue
            model_id, route = entry['model_id'], entry['provider_id']
            primary = model_id not in seen
            seen.add(model_id)
            catalog_id = model_id if primary else model_id + '@' + route
            aliases = list(previous_rows.get(model_id, {}).get('aliases', [])) if primary else []
            if primary and kind in ('llm', 'decision'):
                # Routing may change between refreshes; don't retain a stale primary alias.
                aliases = [alias for alias in aliases if '@' not in alias]
                aliases.append(model_id + '@' + route)
            row: dict[str, Any] = {
                'model_id': catalog_id,
                'model_label': entry['model_label'] + (f' ({entry["provider_label"]})' if kind == 'llm' else ''),
                'creator': entry['model_creator_label'],
                'provider': entry['provider_label'],
                'source_model_id': model_id,
                'serving_provider': route,
                'rates': _rates(entry['pricing_current']['rates']),
            }
            if aliases:
                row['aliases'] = list(dict.fromkeys(aliases))
            if entry.get('is_deprecated'):
                row.update(is_deprecated=True, retirement_date=entry['deprecation']['sunset_at'][:10])
            comments: list[str] = []
            rate = row['rates'][0]
            if kind == 'stt':
                comments.append(
                    f'Published Build/Ship ${rate["build"]}/minute and Scale ${rate["scale"]}/minute. Multiply by 1000/60 and round to six decimals for USD/1000 seconds.'
                )
            if kind == 'tts':
                comments.append(
                    f'Published Build/Ship ${rate["build"]} and Scale ${rate["scale"]} per million characters. Divide by 1000 for USD/1000 characters.'
                )
            if kind == 'decision':
                comments.append(
                    f'LiveKit decision model, served by {route} as {entry.get("provider_model_id") or model_id}. '
                    'Billed by input tokens; LiveKit publishes a zero output rate.'
                )
            if kind == 'llm':
                comments.append(
                    f'LiveKit serving provider: {route}. @provider suffixes are catalog lookup selectors, '
                    'not LiveKit SDK model IDs. The unqualified ID uses the first listed serving provider; '
                    'pass a qualified selector for provider-specific billing.'
                )
            # Only a promotion running at the refresh instant changes what is billed. LiveKit publishes
            # a future promotion's regular rates but not its promotional ones, so a future window is
            # noted and otherwise ignored: the current (regular) rate stays in force until it starts.
            live = [p for p in entry.get('promotions', []) if _instant(p['starts_at']) <= now < _instant(p['ends_at'])]
            upcoming = [p for p in entry.get('promotions', []) if _instant(p['starts_at']) > now]
            if len(live) > 1:
                raise ValueError(f'Multiple LiveKit promotions require review: {model_id}')
            if live:
                promo = live[0]
                regular = _rates(promo['regular_rates'])
                regular_by_metric = {r['metric']: r for r in regular}
                for rate in row['rates']:
                    base = regular_by_metric.get(rate['metric'])
                    if base is None or any(Decimal(rate[t]) > Decimal(base[t]) for t in ('build', 'ship', 'scale')):
                        raise ValueError(f'LiveKit promotion above its regular rate requires review: {model_id}')
                row['promotion'] = {
                    'starts_at': promo['starts_at'],
                    'ends_at': promo['ends_at'],
                    'regular_rates': regular,
                }
                free = all(Decimal(r[t]) == 0 for r in row['rates'] for t in ('build', 'ship', 'scale'))
                comments.append(
                    f'{"Zero-price" if free else "Discounted"} promotion from {promo["starts_at"]} until '
                    f'{promo["ends_at"]}, then regular rates resume.'
                )
            for promo in upcoming:
                comments.append(
                    f'LiveKit announces a promotion from {promo["starts_at"]} until {promo["ends_at"]} without '
                    'publishing its rate; the regular rate is kept.'
                )
            _keep_past_promotions(row, comments, previous_rows.get(catalog_id), live, now)
            row['price_comments'] = ' '.join(comments)
            inference[kind].append(row)
    return {
        'source_url': PRICING_URL,
        'checked_date': checked.isoformat(),
        'source_format': 'Structured pricing data embedded in the official page; excludes sunset and unlisted rows.',
        'inference': inference,
    }


def refresh(previous: dict[str, Any], checked: date) -> dict[str, Any]:
    """Fetch the official page; ordinary generation remains offline and reproducible."""
    request = Request(PRICING_URL, headers={'User-Agent': 'voice-prices LiveKit pricing importer'})
    with urlopen(request, timeout=30) as response:
        return normalize(page_data(response.read().decode()), previous, checked, datetime.now(timezone.utc))
