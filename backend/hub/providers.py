"""Provider choices frozen for the historical hub migrations."""


def connector_choices() -> list[tuple[str, str]]:
    return [
        ("mailru", "Mail.ru"),
        ("yandex", "Yandex Mail"),
        ("gmail", "Gmail"),
        ("telegram", "Telegram"),
    ]
