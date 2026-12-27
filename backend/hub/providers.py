"""Provider choices frozen for the historical hub migrations."""


def connector_choices() -> list[tuple[str, str]]:
    return [
        ("mailru", "Mail.ru"),
        ("yandex", "Яндекс Почта"),
        ("gmail", "Gmail"),
        ("telegram", "Telegram"),
    ]
