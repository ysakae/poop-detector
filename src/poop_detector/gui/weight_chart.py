"""体重の測定値と日ごとの摂取カロリーを、日数に比例するグラフの座標に変換する。"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import ClassVar

from ..records.feeding_advice import DayIntake
from ..records.weights import Weight


@dataclass(frozen=True)
class WeightPoint:
    """測定点の座標、表示値、詳細の表示位置。"""

    x: int
    y: int
    day: date
    grams: int
    tooltip_x: int
    tooltip_y: int


@dataclass(frozen=True)
class IntakeBar:
    """1日分の棒（主食とおやつを積む）の座標と、詳細の文。"""

    x: int
    width: float
    main_y: float
    main_height: float
    treat_y: float
    treat_height: float
    unknown: bool
    label: str
    lines: tuple[str, ...]
    tooltip_x: int


@dataclass(frozen=True)
class IntakePanel:
    """体重のグラフの下に置く、摂取カロリーの段。"""

    top: ClassVar[int] = 238
    bottom: ClassVar[int] = 318
    legend_y: ClassVar[int] = 224
    bars: list[IntakeBar]
    kcal: list[tuple[int, int]]
    target: str
    treat: bool


@dataclass(frozen=True)
class WeightChart:
    """測定点と両軸の目盛りを持つ描画用の値。"""

    left: ClassVar[int] = 56
    right: ClassVar[int] = 384
    top: ClassVar[int] = 24
    bottom: ClassVar[int] = 184
    points: list[WeightPoint]
    dates: list[tuple[int, str]]
    grams: list[tuple[int, int]]
    intake: IntakePanel | None = None

    @property
    def height(self) -> int:
        """viewBox の高さ。カロリーの段があれば、その分だけ伸ばす。"""
        return 216 if self.intake is None else 330


def _gram_step(span: int) -> int:
    # 4区間を目安とし、目盛りは 1、2、5 のいずれかの桁で揃える。
    target = (span + 3) // 4
    magnitude = int(10 ** (len(str(target)) - 1))
    return next(magnitude * factor for factor in (1, 2, 5, 10) if magnitude * factor >= target)


def _kcal_text(kcal: float) -> str:
    return f"{kcal:,.0f} kcal"


class XPosition:
    """日付を横軸の位置に変える。棒があるときは両端に半日分の余白を取る。"""

    def __init__(self, first: date, days: int, padding: float) -> None:
        self.first, self.days, self.padding = first, days, padding

    def __call__(self, day: date) -> int:
        width = WeightChart.right - WeightChart.left
        span = self.days + 2 * self.padding
        fraction = ((day - self.first).days + self.padding) / span if span else 0.5
        return WeightChart.left + round(width * fraction)


def _intake_panel(
    days: Sequence[DayIntake],
    targets: Mapping[date, float],
    x_position: XPosition,
    bar_width: float,
) -> IntakePanel:
    peak = max([day.known_kcal for day in days] + list(targets.values()) + [1.0])
    step = _gram_step(max(1, round(peak)))
    high = (round(peak) + step - 1) // step * step

    def y_position(kcal: float) -> float:
        height = IntakePanel.bottom - IntakePanel.top
        return IntakePanel.bottom - height * kcal / high

    bars = []
    for day in days:
        x = x_position(day.day)
        main_top = y_position(day.main_kcal)
        total_top = y_position(day.known_kcal)
        goal = targets.get(day.day)
        parts = [f"主食 {_kcal_text(day.main_kcal)}", f"おやつ {_kcal_text(day.treat_kcal)}"]
        if goal is not None:
            parts.append(f"目安 {_kcal_text(goal)}")
        unknown = day.unknown_count > 0
        lines = [*parts, "カロリー不明の記録あり"] if unknown else parts
        label = f"{day.day.isoformat()} {'・'.join(parts)}" + ("（一部不明）" if unknown else "")
        bars.append(
            IntakeBar(
                x=x,
                width=bar_width,
                main_y=round(main_top, 1),
                main_height=round(IntakePanel.bottom - main_top, 1),
                treat_y=round(total_top, 1),
                treat_height=round(main_top - total_top, 1),
                unknown=unknown,
                label=label,
                lines=(f"{day.day.month}/{day.day.day}", *lines),
                tooltip_x=min(max(x - 75, 8), WeightChart.right + 8 - 150) - x,
            )
        )
    line = " ".join(
        f"{x_position(day)},{round(y_position(kcal), 1)}" for day, kcal in sorted(targets.items())
    )
    return IntakePanel(
        bars,
        [(round(y_position(kcal)), kcal) for kcal in range(high, -1, -step)],
        line,
        any(day.treat_kcal > 0 for day in days),
    )


def weight_chart(
    rows: Sequence[Weight],
    intake: Sequence[DayIntake] = (),
    targets: Mapping[date, float] | None = None,
) -> WeightChart:
    """測定日順の行から、各点と目盛りの位置を求める。

    intake に給餌の記録がある日があれば、同じ横軸で摂取カロリーの段を作る。
    targets はその日の必要カロリーで、記録のある日の範囲だけ線にする。
    """
    if not rows:
        return WeightChart([], [], [])
    fed = [day for day in intake if day.grams > 0 or day.known_kcal > 0 or day.unknown_count]
    first = min([rows[0].day] + [day.day for day in fed])
    last = max([rows[-1].day] + [day.day for day in fed])
    days = (last - first).days
    low, high = min(row.grams for row in rows), max(row.grams for row in rows)
    padding = max(10, (high - low + 9) // 10)
    low, high = max(0, low - padding), high + padding
    step = _gram_step(high - low)
    low = low // step * step
    high = (high + step - 1) // step * step
    x_position = XPosition(first, days, 0.5 if fed else 0)

    def y_position(grams: int) -> int:
        height = WeightChart.bottom - WeightChart.top
        return WeightChart.bottom - round(height * (grams - low) / (high - low))

    intervals = max(1, min(days, 3))
    ticks = [first + timedelta(days=round(days * index / intervals)) for index in range(intervals)]
    if days:
        ticks.append(last)
    date_format = "{0.month}/{0.day}" if first.year == last.year else "{0.year}/{0.month}/{0.day}"

    points = []
    for row in rows:
        x, y = x_position(row.day), y_position(row.grams)
        tooltip_x = min(max(x - 56, 8), 280) - x
        tooltip_y = -54 if y >= 62 else 12
        points.append(WeightPoint(x, y, row.day, row.grams, tooltip_x, tooltip_y))

    panel = None
    if fed:
        unit = (WeightChart.right - WeightChart.left) / (days + 1)
        shown = {
            day: kcal for day, kcal in (targets or {}).items() if fed[0].day <= day <= fed[-1].day
        }
        panel = _intake_panel(fed, shown, x_position, round(min(14.0, max(1.5, unit * 0.7)), 1))

    return WeightChart(
        points,
        [(x_position(day), date_format.format(day)) for day in ticks],
        [(y_position(grams), grams) for grams in range(high, low - 1, -step)],
        panel,
    )
