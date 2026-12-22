"""4.11.0: a chosen radio button must be visible in both themes."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QRect
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QStyle, QStyleOptionButton

from omr_grader.ui.theme import Theme, _TokenProxyStyle, tokens_for


def _drawn(style: _TokenProxyStyle, state: QStyle.StateFlag, window: str) -> QImage:
    option = QStyleOptionButton()
    option.rect = QRect(0, 0, 18, 18)
    option.state = QStyle.StateFlag.State_Enabled | state
    image = QImage(18, 18, QImage.Format.Format_RGB32)
    image.fill(QColor(window))
    painter = QPainter(image)
    style.drawPrimitive(QStyle.PrimitiveElement.PE_IndicatorRadioButton, option, painter)
    painter.end()
    return image


@pytest.mark.parametrize("theme", list(Theme))
def test_a_chosen_radio_button_has_a_ring_and_a_dot(qtbot, theme):
    tokens = tokens_for(theme)
    style = _TokenProxyStyle(tokens)
    window = tokens.qss_values()["window"]

    chosen = _drawn(style, QStyle.StateFlag.State_On, window)
    assert chosen.pixelColor(9, 9) == QColor(tokens.check_icon_color)
    assert chosen.pixelColor(1, 9) == QColor(tokens.checkbox_checked_border)

    other = _drawn(style, QStyle.StateFlag.State_Off, window)
    assert other.pixelColor(9, 9) == QColor(tokens.checkbox_bg)
    assert other.pixelColor(1, 9) == QColor(tokens.checkbox_border)
