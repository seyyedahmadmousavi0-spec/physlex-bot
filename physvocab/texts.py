"""All user-facing message builders (HTML parse mode)."""
from __future__ import annotations

from datetime import date
from urllib.parse import quote

from . import jalali
from .db import Chat
from .quiz import ltr, pronunciation, rtl
from .textutil import esc, fa_num, pct
from .words import CATEGORIES, LEVELS, Word

MEDALS = ["🥇", "🥈", "🥉"]

TITLES = [  # (minimum correct answers, title)
    (0, "نوآموز 🌱"),
    (5, "دانشجوی کنجکاو 🔭"),
    (15, "آزمایشگر ⚗️"),
    (30, "نظریه‌پرداز 🧮"),
    (60, "فیزیک‌دان 🧠"),
    (100, "استاد واژگان 🎓"),
    (200, "افسانه‌ی فیزیک ⚛️"),
]


def title_for(correct: int) -> str:
    t = TITLES[0][1]
    for need, name in TITLES:
        if correct >= need:
            t = name
    return t


def difficulty_label(rate: float) -> str:
    if rate >= 0.85:
        return "خیلی آسان 😎"
    if rate >= 0.6:
        return "متوسط 🙂"
    if rate >= 0.35:
        return "سخت 😅"
    return "خیلی سخت 🔥"


def links(term: str) -> str:
    wiki = "https://en.wiktionary.org/wiki/" + quote(term.replace(" ", "_"))
    goog = "https://www.google.com/search?q=" + quote(f"how to pronounce {term}")
    return f'<a href="{wiki}">Wiktionary</a> · <a href="{goog}">Google</a>'


def cat_line(word: Word) -> str:
    fa, _en, emoji = CATEGORIES.get(word.category, ("", "", "🔹"))
    return f"{emoji} {esc(fa)} · {esc(LEVELS.get(word.level, ''))}"


def reveal_text(word: Word, total: int, correct: int, first_name: str | None, streaks: list, review: bool) -> str:
    """Answer post. Every line is in one language: English lines left-to-right, Persian lines right-to-left."""
    head = "پاسخ مرور" if review else "پاسخ کلمه‌ی امروز"
    lines = [rtl(f"🔔 <b>{head}</b>"), "",
             ltr(f"<b>{esc(word.term)}</b>"),
             rtl(f"<b>{esc(word.fa_display)}</b>")]
    pron = pronunciation(word)
    if pron:
        lines.append(rtl(f"🗣 تلفظ: {esc(pron)}"))
    lines.append(rtl(cat_line(word)))
    lines.append("")
    if word.def_en:
        lines.append(ltr(f"📖 {esc(word.def_en)}"))
    if word.def_fa:
        lines.append(rtl(f"📘 {esc(word.def_fa)}"))
    if word.example:
        lines.append(ltr(f"✏️ <i>{esc(word.example)}</i>"))
    if word.etymology:
        lines.append(ltr(f"🌱 {esc(word.etymology)}"))
    lines.append(ltr(f"🔊 {links(word.term)}"))
    lines.append("")
    if total <= 0:
        lines.append(rtl("📊 این بار کسی جواب نداد 😅"))
    else:
        rate = correct / total
        lines.append(rtl(f"📊 {pct(rate)} از {fa_num(total)} نفر درست جواب دادند — {difficulty_label(rate)}"))
        if first_name:
            lines.append(rtl(f"🥇 سریع‌ترین پاسخ درست: {esc(first_name)}"))
        if streaks:
            s = "، ".join(f"{esc(n)} ({fa_num(k)} روز)" for n, k in streaks)
            lines.append(rtl(f"🔥 استریک: {s}"))
    return "\n".join(lines)


def board_lines(rows, with_accuracy: bool = True) -> list[str]:
    out = []
    for i, r in enumerate(rows):
        mark = MEDALS[i] if i < 3 else f"{fa_num(i + 1)}."
        extra = f" از {fa_num(r['answered'])}" if with_accuracy else ""
        out.append(f"{mark} {esc(r['name'])} — {fa_num(r['correct'])} امتیاز{extra}")
    return out


def top_text(title: str, rows) -> str:
    if not rows:
        return f"🏆 <b>{esc(title)}</b>\n\nهنوز کسی امتیازی نگرفته است. با کوییز امشب شروع کنید! 💪"
    return f"🏆 <b>{esc(title)}</b>\n\n" + "\n".join(board_lines(rows))


def weekly_text(start: date, end: date, polls, rows, hardest) -> str:
    lines = [f"📅 <b>مرور هفتگی واژه‌ها</b>", f"{jalali.fmt(start)} تا {jalali.fmt(end)}", "", "📚 <b>کلمه‌های این هفته</b>"]
    for p in polls:                                   # English and Persian on separate lines
        lines.append(ltr(f"• <b>{esc(p['term'])}</b>"))
        lines.append(rtl(f"   {esc(p['fa'])}"))
    if hardest is not None:
        r = hardest["correct_votes"] / hardest["total_votes"]
        lines += ["", f"😅 سخت‌ترین کلمه: <b>{esc(hardest['term'])}</b> ({pct(r)} درست)"]
    if rows:
        lines += ["", f"🎖 <b>واژه‌شناس هفته: {esc(rows[0]['name'])}</b>", ""]
        lines += board_lines(rows[:5])
    else:
        lines += ["", "این هفته کسی امتیازی نگرفت. هفته‌ی بعد جبران کنید! 😉"]
    return "\n".join(lines)


def monthly_text(label: str, rows, n_quizzes: int) -> str:
    lines = [f"🏅 <b>برترین‌های {esc(label)}</b>", f"{fa_num(n_quizzes)} کوییز در این ماه برگزار شد.", ""]
    lines += board_lines(rows[:5])
    if rows:
        lines += ["", f"🎉 تبریک به <b>{esc(rows[0]['name'])}</b>؛ قهرمان ماه!"]
    return "\n".join(lines)


def stats_text(name: str, correct: int, answered: int, streak: int, rank) -> str:
    acc = pct(correct / answered) if answered else "—"
    lines = [f"📈 <b>آمار {esc(name)}</b>", "",
             f"🎖 عنوان: {title_for(correct)}",
             f"✅ پاسخ درست: {fa_num(correct)} از {fa_num(answered)} ({acc})",
             f"🔥 استریک فعلی: {fa_num(streak)} روز"]
    if rank:
        lines.append(f"🏆 رتبه در جدول کل: {fa_num(rank[0])} از {fa_num(rank[1])}")
    nxt = next((need for need, _ in TITLES if need > correct), None)
    if nxt:
        lines.append(f"⏭ تا عنوان بعدی: {fa_num(nxt - correct)} پاسخ درست دیگر")
    return "\n".join(lines)


def reveal_line(quiz_time: str, minutes: int) -> str:
    """'⏳ فرصت پاسخ: ۷ ساعت · انتشار پاسخ ساعت ۲۳:۰۰'"""
    h, m = (int(x) for x in quiz_time.split(":"))
    total = h * 60 + m + int(minutes)
    clock = fa_num(f"{total // 60 % 24:02d}:{total % 60:02d}") + (" فردا" if total >= 1440 else "")
    span = f"{fa_num(minutes // 60)} ساعت" if minutes % 60 == 0 else f"{fa_num(minutes)} دقیقه"
    return f"⏳ فرصت پاسخ: {span} · انتشار پاسخ ساعت {clock}"


def settings_text(chat: Chat, n_words: int, reveal_after_min: int | None = None) -> str:
    cats = chat.category_set
    cat_names = "همه" if not cats else "، ".join(CATEGORIES[c][0] for c in CATEGORIES if c in cats)
    lvls = chat.level_set
    lvl_names = "همه" if not lvls else "، ".join(LEVELS[c] for c in LEVELS if c in lvls)
    state = "فعال ✅" if chat.enabled else "متوقف ⏸"
    reveal = f"{reveal_line(chat.quiz_time, reveal_after_min)}\n" if reveal_after_min else ""
    return (f"⚙️ <b>تنظیمات این گروه</b>\n\n"
            f"وضعیت: {state}\n"
            f"ساعت کوییز روزانه: {fa_num(chat.quiz_time)} (به وقت تهران)\n"
            f"{reveal}"
            f"شاخه‌ها: {esc(cat_names)}\n"
            f"سطح‌ها: {esc(lvl_names)}\n"
            f"تعداد واژه‌های در دسترس: {fa_num(n_words)}")


HELP_USER = """🤖 <b>ربات واژگان تخصصی فیزیک</b>

هر شب یک اصطلاح تخصصی انگلیسی فیزیک به‌صورت کوییز ۴گزینه‌ای در گروه گذاشته می‌شود و چند ساعت بعد پاسخ کامل، تعریف، ریشه‌ی کلمه و آمار منتشر می‌شود.

<b>دستورهای همه:</b>
/word — یک کوییز تمرینی فوری (امتیاز ندارد)
/review — مرور کلماتی که قبلاً غلط زده‌اید
/top — جدول امتیاز هفته (<code>/top month</code> ماه، <code>/top all</code> کل)
/mystats — آمار و عنوان شخصی شما
/pronounce eigenvalue — تلفظ و ریشه‌ی یک اصطلاح
/suggest term | معادل فارسی | شاخه | تعریف — پیشنهاد اصطلاح جدید
/categories — شاخه‌ها و تعداد واژه‌ها"""

HELP_ADMIN = """

<b>دستورهای مدیران گروه:</b>
/setup — فعال‌سازی ربات در این گروه (در تاپیک موردنظر بزنید)
/settings — نمایش تنظیمات
/settime 20:00 — ساعت کوییز روزانه
/pause و /resume — توقف و ادامه‌ی کوییز روزانه
/enable شاخه و /disable شاخه — روشن/خاموش کردن یک شاخه (/enable all برای همه)
/level basic intermediate advanced — محدود کردن سطح‌ها (/level all برای همه)
/preview — پیش‌نمایش کوییز بعدی در پیوی شما
/skip — انتخاب مجدد کلمه‌ی بعدی
/setnext term — تعیین کلمه‌ی بعدی
/postnow — ارسال فوری کوییز امروز (اگر هنوز ارسال نشده)
/revealnow — انتشار فوری پاسخ کوییز امروز
/addword term | فارسی | شاخه | سطح | تعریف انگلیسی | تعریف فارسی | مثال
/delword term — حذف یک واژه
/suggestions، /approve شماره، /reject شماره — مدیریت پیشنهادها"""

WELCOME_GROUP = ("سلام! 👋 من ربات واژگان تخصصی فیزیک هستم.\n"
                 "یکی از مدیران گروه دستور /setup را بزند تا کوییز روزانه فعال شود. راهنما: /help")
