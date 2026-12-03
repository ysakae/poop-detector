"""トイレシートのイタズラ検知のテスト。"""

from poop_detector.notifications import ToiletNotifier


class Messages(ToiletNotifier):
    def __init__(self):
        super().__init__(True, "ポチ")
        self.messages = []

    def _deliver(self, message, *, early_alert, path=""):
        self.messages.append((message, path))
        return True


def test_mischief_message_asks_to_check_the_sheet():
    notifier = Messages()
    assert notifier.send_sheet_mischief()
    message, path = notifier.messages[0]
    assert message == (
        "ポチのトイレのシートが荒らされたようです。誤食しないよう、シートを確認してください。"
    )
    assert path == "/"
