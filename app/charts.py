"""Turns numbers into the shapes the dashboard charts draw (SVG coordinates).

Everything here is plain arithmetic, so it can be tested without a browser.
Templates only print what these functions return; every coordinate is a number
formatted here, never text that came from a customer.
"""

import math


def f(value: float) -> str:
    """A coordinate as short text, e.g. 12.5 or 40."""
    text = f"{value:.1f}"
    return text[:-2] if text.endswith(".0") else text


def nice_ceiling(maximum: float, intervals: int = 4) -> tuple[int, int]:
    """(step, top) for an axis that starts at 0: whole numbers, 1/2/5 steps."""
    if maximum <= 0:
        return 1, intervals
    raw = maximum / intervals
    magnitude = 10 ** math.floor(math.log10(raw)) if raw >= 1 else 1
    for multiple in (1, 2, 2.5, 3, 4, 5, 6, 8, 10):
        step = multiple * magnitude
        if step != int(step):
            continue  # counts are whole numbers, so the axis steps are too
        if step * intervals >= maximum:
            return int(step), int(step) * intervals
    return int(10 * magnitude), int(10 * magnitude) * intervals


def _axis(maximum: float, top_y: float, base_y: float, intervals: int = 4) -> tuple[list[dict], int]:
    step, top = nice_ceiling(maximum, intervals)
    ticks = [
        {"y": f(base_y - (base_y - top_y) * i / intervals), "label": str(step * i)} for i in range(intervals + 1)
    ]
    return ticks, top


def _highlight(values: list[int]) -> int | None:
    """The tallest bar (the latest one if tied). None when everything is zero."""
    if not values or max(values) <= 0:
        return None
    top = max(values)
    return max(i for i, v in enumerate(values) if v == top)


# --- 3D-style bar chart ----------------------------------------------------------------


def bar_chart(values: list[int], labels: list[str], width: int = 520, height: int = 270) -> dict:
    left, right, top, bottom = 44, 16, 24, 34
    base = height - bottom
    ticks, axis_top = _axis(max(values, default=0), top + 16, base)
    n = max(len(values), 1)
    slot = (width - left - right) / n
    bar_w = min(slot * 0.42, 46)
    depth = bar_w * 0.32
    hot = _highlight(values)
    bars = []
    for i, value in enumerate(values):
        h = (base - (top + 16)) * (value / axis_top) if axis_top else 0
        x = left + slot * i + (slot - bar_w - depth) / 2
        y = base - h  # top of the front face
        bars.append(
            {
                "front": f"{f(x)},{f(y + depth)} {f(x + bar_w)},{f(y + depth)} {f(x + bar_w)},{f(base)} {f(x)},{f(base)}",
                "top": f"{f(x)},{f(y + depth)} {f(x + depth)},{f(y)} {f(x + bar_w + depth)},{f(y)} {f(x + bar_w)},{f(y + depth)}",
                "side": f"{f(x + bar_w)},{f(y + depth)} {f(x + bar_w + depth)},{f(y)} {f(x + bar_w + depth)},{f(base - depth)} {f(x + bar_w)},{f(base)}",
                "label": labels[i] if i < len(labels) else "",
                "label_x": f(x + (bar_w + depth) / 2),
                "value": value,
                "hot": i == hot,
                "delay": f"{i * 0.08:.2f}s",
            }
        )
    return {"width": width, "height": height, "left": left, "right": f(width - right), "base": f(base),
            "label_y": f(height - 10), "ticks": ticks, "bars": bars}


# --- step line chart ------------------------------------------------------------------


def step_line(values: list[int], labels: list[str], width: int = 520, height: int = 270) -> dict:
    left, right, top, bottom = 44, 16, 24, 34
    base = height - bottom
    ticks, axis_top = _axis(max(values, default=0), top + 16, base)
    n = max(len(values), 1)
    slot = (width - left - right) / n

    def y_of(value: int) -> float:
        return base - (base - (top + 16)) * (value / axis_top) if axis_top else base

    line = f"M{f(left)},{f(y_of(values[0]) if values else base)}"
    area = f"M{f(left)},{f(base)} L{f(left)},{f(y_of(values[0]) if values else base)}"
    previous_y = y_of(values[0]) if values else base
    for i, value in enumerate(values):
        x0, x1 = left + slot * i, left + slot * (i + 1)
        y = y_of(value)
        if i:
            line += f" V{f(y)}"
            area += f" V{f(y)}"
        line += f" H{f(x1)}"
        area += f" H{f(x1)}"
        previous_y = y
    area += f" V{f(base)} Z"

    # About six evenly spread labels, whatever the number of points.
    every = max(1, math.ceil(n / 6))
    shown = [
        {"x": f(left + slot * (i + 0.5)), "label": labels[i]}
        for i in range(0, n, every)
        if i < len(labels)
    ]
    return {"width": width, "height": height, "left": left, "right": f(width - right), "base": f(base),
            "label_y": f(height - 10), "ticks": ticks, "line": line, "area": area, "labels": shown,
            "empty": not values or max(values) == 0}


# --- gauge ---------------------------------------------------------------------------------


def _polar(cx: float, cy: float, r: float, percent: float) -> tuple[float, float]:
    """A point on a semicircle: 0% is the left end, 100% the right end."""
    angle = math.pi * (1 - percent / 100)
    return cx + r * math.cos(angle), cy - r * math.sin(angle)


def gauge(percent: float | None, width: int = 340, height: int = 200) -> dict:
    cx, cy, radius = width / 2, height - 36, 118
    value = 0 if percent is None else max(0, min(100, percent))
    ticks = []
    for i in range(0, 101, 2):
        major = i % 25 == 0
        inner = radius - (22 if major else 14)
        x1, y1 = _polar(cx, cy, inner, i)
        x2, y2 = _polar(cx, cy, radius, i)
        ticks.append({"x1": f(x1), "y1": f(y1), "x2": f(x2), "y2": f(y2), "major": major, "on": i <= value and value > 0})
    labels = []
    for i in (0, 25, 50, 75, 100):
        x, y = _polar(cx, cy, radius - 38, i)
        labels.append({"x": f(x), "y": f(y + 4), "text": str(i)})
    return {"width": width, "height": height, "cx": f(cx), "cy": f(cy), "ticks": ticks, "labels": labels,
            "value": value, "has_value": percent is not None}


# --- donut ----------------------------------------------------------------------------------


def donut(segments: list[tuple[str, int, str]], radius: float = 74) -> dict:
    """segments: (label, count, tone). Returns dash settings for stroked circle arcs."""
    circumference = 2 * math.pi * radius
    total = sum(count for _, count, _ in segments)
    live = [s for s in segments if s[1] > 0]
    gap = 4 if len(live) > 1 else 0
    offset = 0.0
    arcs = []
    for label, count, tone in segments:
        share = count / total if total else 0
        length = max(circumference * share - gap, 0) if count else 0
        arcs.append(
            {"label": label, "count": count, "tone": tone, "pct": round(share * 100),
             "dash": f(length), "rest": f(circumference - length), "offset": f(-offset)}
        )
        offset += circumference * share
    return {"radius": f(radius), "circumference": f(circumference), "total": total, "arcs": arcs}


# --- sparkline (the tiny bars in each number card) ------------------------------------------


def sparkline(values: list[int], width: int = 78, height: int = 40) -> dict:
    n = max(len(values), 1)
    gap = 5
    bar_w = (width - gap * (n - 1)) / n
    top = max(values, default=0)
    hot = _highlight(values)
    bars = []
    for i, value in enumerate(values):
        h = 6 if top == 0 else max(6, (height - 2) * value / top)
        bars.append({"x": f(i * (bar_w + gap)), "y": f(height - h), "h": f(h), "w": f(bar_w),
                     "hot": i == hot, "delay": f"{i * 0.05:.2f}s"})
    return {"width": width, "height": height, "bars": bars}
