"""Fixed lists shared by several pipeline steps."""

# Personal / free email providers. A domain in this set is never treated as a
# company's domain. Used by extraction (guards) and enrichment (is_free_email).
FREE_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        # Google
        "gmail.com",
        "googlemail.com",
        # Yahoo
        "yahoo.com",
        "yahoo.co.in",
        "yahoo.co.uk",
        "yahoo.in",
        "ymail.com",
        "rocketmail.com",
        # Microsoft
        "outlook.com",
        "outlook.in",
        "hotmail.com",
        "hotmail.co.uk",
        "live.com",
        "msn.com",
        # Apple
        "icloud.com",
        "me.com",
        "mac.com",
        # Privacy-focused
        "proton.me",
        "protonmail.com",
        "pm.me",
        "tutanota.com",
        "tuta.io",
        # Others
        "aol.com",
        "gmx.com",
        "gmx.net",
        "mail.com",
        "zoho.com",
        "zohomail.com",
        "yandex.com",
        "yandex.ru",
        "rediffmail.com",
        "fastmail.com",
        "hey.com",
        "qq.com",
        "163.com",
    }
)
