"""Whether what someone said on a call is a clear yes (`quick.confirm_first`).

Word lists, not a model: whatever text a model was fed can't talk them into a yes. They only
have to be right about short answers to "shall I do this?". Anything else is "unclear" and the
user is asked again; "OK" is listed in every script, so it works whatever language they speak.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Literal

# Count wherever they appear in a sentence that is not a question.
YES = """
yes, yeah, yep, yup, okay, ok, okey, okej, oké, go ahead, do it, please do, go for it, of course, sure thing, sounds good,
that s fine, that s right, all right, alright, send it, run it, no problem, no worries, uh huh,
sí, sì, sip, adelante, hazlo, hágalo, de acuerdo, por supuesto, desde luego, está bien, me parece bien, puedes hacerlo, así es,
eso es, mándalo, envíalo, no hay problema, sin problema, ningún problema, endavant, d acord, fes ho, és clar, cap problema,
ados, aurrera, sim, com certeza, tá bom, está bem, tudo bem, pode ser, pode fazer, pode ir, faça isso, sem problema,
oui, ouais, d accord, vas y, allez y, bien sûr, c est bon, fais le, faites le, pas de problème, pas de souci,
va bene, d accordo, fallo, nessun problema, jawohl, mach das, mach es, mach mal, tu das, in ordnung, einverstanden, kein problem,
jawel, doe maar, is goed, akkoord, geen probleem, gör det, gjør det, gør det, inga problem, ikke noe problem, intet problem,
kyllä, tee se, ei ongelmaa, zrób to, zgoda, nie ma problemu, udělej to, není problém, u redu, uradi to, nema problema,
fă o, de acord, nicio problemă, igen, rendben, csináld, nem probléma, evet, tamam, sorun yok, sorun değil,
ναι, εντάξει, οκ, προχώρα, κανένα πρόβλημα, ок, окей, ага, конечно, сделай, без проблем, нет проблем, не проблема,
звісно, гаразд, зроби, немає проблем, разбира се, няма проблем,
نعم, أيوه, ايوه, أيوة, ايوة, موافق, اوكي, أوكي, بالتأكيد, لا مشكلة, مفيش مشكلة, בסדר, אוקיי, אוקי, אין בעיה,
بله, آره, باشه, اوکی, مشکلی نیست, हाँ, हां, ठीक है, बिल्कुल, कर दो, ओके, कोई बात नहीं, হ্যাঁ, হ্যা, ঠিক আছে, ওকে,
ہاں, ٹھیک ہے, اوکے, oke, silakan, lanjutkan, setuju, tidak masalah, tak apa, vâng, đồng ý, làm đi, không sao,
không vấn đề gì, sige, walang problema, ndiyo, hamna shida,
그래요, 좋아요, 좋습니다, 해줘, 해 줘, 해주세요, 해 주세요, 맞아요, 맞습니다, 진행해, 오케이, 문제없어요
"""
# Count only when they are the whole clause: in a longer one they are too often something else
# ("si" is also "if", "da" also "from the", "correct" also "the correct name").
YES_ALONE = """
ya, sure, right, fine, good, great, perfect, exactly, absolutely, definitely, correct, affirmative, confirm, i confirm, confirmed,
proceed, go, aye, mhm, mm hmm, si, claro, vale, venga, dale, órale, ándale, bien, bueno, sale, tira, procede, listo, correcto,
exacto, perfecto, confirmo, confirmado, afirmativo, bai, isso, beleza, pode, perfeito, tá, vai, manda, certainement, parfait,
exactement, je confirme, bon, certo, procedi, perfetto, esatto, confermo, ja, jo, jep, jup, japp, jepp, klar, alles klar, genau,
gerne, gern, natürlich, mach, passt, gut, prima, goed, zeker, natuurlijk, visst, absolut, självklart, selvfølgelig, fint,
joo, juu, selvä, hyvä, tak, jasne, pewnie, dobrze, dobra, oczywiście, potwierdzam, ano, áno, jasně, dobře, dobre, naravno,
može, da, sigur, desigur, bine, persze, jó, olur, tabii, tabi, elbette, βέβαια, φυσικά, да, так, давай, давайте, хорошо, ладно,
подтверждаю, верно, добре, أكيد, اكيد, تمام, حسنا, حسنًا, ماشي, اي, طيب, כן, בטח, סבבה, קדימה, حتما, حتماً, जी, जी हाँ, ज़रूर, জি,
অবশ্যই, جی, ضرور, iya, boleh, tentu, baik, có, ừ, được, đúng, oo, opo, sawa, 네, 예, 응, 그래, 좋아, 맞아, 물론
"""
# Said with a yes, they change nothing.
FILLER = """
oh, ah, eh, um, uh, hmm, mm, well, please, thanks, thank you, pues, por favor, gracias, bitte, danke, s il te plaît, s il vous plaît,
merci, grazie, per favore, obrigado, obrigada, alsjeblieft, tack, takk, proszę, пожалуйста, ну
"""
# "Yes, why not": not a no.
NOT_A_NO = "why not, por qué no, cómo no, porque não, por que não, pourquoi pas, perché no, warum nicht, waarom niet, почему нет"
# Any of these next to a yes makes it unclear; without one, it is a no.
NO = """
no, nope, nah, not, never, don t, dont, won t, can t, cannot, shouldn t, didn t, isn t, stop, wait, hold on, cancel, but, negative,
nunca, jamás, ni, tampoco, espera, espere, espérate, cancela, déjalo, olvídalo, pero, da igual, ez,
não, nao, nem, mas, deixa, non, ne, n, pas, jamais, attends, attendez, arrête, annule, mais, mai, aspetta, annulla, però,
nein, nee, nicht, kein, keine, nie, niemals, warte, stopp, aber, niet, geen, nooit, wacht, maar,
nej, nei, inte, ikke, aldrig, aldri, vänta, vent, ei, älä, odota, czekaj, ale, nemoj, čekaj, počkej, nu, stai,
nem, várj, hayır, yok, olmaz, değil, yapma, dur, bekle, όχι, μην, μη, δεν, περίμενε,
нет, не, стой, подожди, отмена, но, ні, але, зачекай, стій, недей, чакай,
لا, لأ, ليس, مش, ما, انتظر, استنى, توقف, نه, نکن, صبر, לא, אל, חכה, עצור, רגע,
नहीं, नही, मत, ना, रुको, না, নয়, نہیں, مت, tidak, jangan, nggak, enggak, gak, bukan, tunggu, không, đừng, chưa, khoan,
hindi, huwag, wag, teka, hapana, 아니, 아니요, 아니오, 아뇨, 안, 안돼, 하지, 하지마, 마세요, 잠깐, 취소, 싫어
"""
# Written without spaces between words: looked for anywhere in the text.
UNSPACED_YES = """
好的, 好啊, 好吧, 是的, 可以, 做吧, 确认, 確認, 同意, 没问题, 沒問題, 没有问题, 沒有問題, はい, うん, ええ, お願い, いいよ, いいですよ, どうぞ, 了解, もちろん,
やって, オーケー, オッケー, 問題ない, 問題ありません, ใช่, ได้, ตกลง, โอเค, เอาเลย, ไม่มีปัญหา
"""
UNSPACED_YES_ALONE = "好, 是, 对, 對, 行, 嗯, ครับ, ค่ะ"
UNSPACED_NO = """
不, 别, 別, 没, 沒, 等, 停, 取消, いいえ, いや, だめ, ダメ, 駄目, やめ, ない, ません, 待, 違, キャンセル, ไม่, อย่า, หยุด, รอ
"""

_ENDS = ".!?…。！？؟;\n"  # ";" is the Greek question mark
_QUESTION = ("?", "？", "؟", ";")


def _words(text: str) -> str:
    """Lower-case words with one space around each; anything but letters, marks and digits is a space."""
    kept = "".join(ch if unicodedata.category(ch)[0] in "LMN" else " " for ch in unicodedata.normalize("NFC", text).casefold())
    return f" {' '.join(kept.split())} "


def _listed(*lists: str) -> list[str]:
    """The phrases of the lists, longest first ("no problem" before "no")."""
    phrases = {_words(p) for one in lists for p in one.split(",")} - {"  "}
    return sorted(phrases, key=len, reverse=True)


_NOT_A_NO = re.compile(rf"¿?\b({'|'.join(p.strip() for p in NOT_A_NO.split(','))})\b\s*\??", re.IGNORECASE)
_YES, _NO = _listed(YES), _listed(NO)
_ALONE = {w for p in _listed(YES_ALONE, FILLER) for w in p.split()}
_ALONE_YES = set(_listed(YES_ALONE))
_U_YES, _U_ALONE, _U_NO = ([p.strip() for p in _listed(x)] for x in (UNSPACED_YES, UNSPACED_YES_ALONE, UNSPACED_NO))


def _cut(text: str, phrases: list[str]) -> tuple[str, bool]:
    """`text` without the phrases, and whether any was there. "|" keeps what was around one apart."""
    found = False
    for p in phrases:
        while p in text:
            text, found = text.replace(p, " | ", 1), True
    return text, found


def answer(said: str) -> Literal["yes", "no", "unclear"]:
    """What the user's words since a yes-or-no question amount to."""
    yes = no = False
    said = _NOT_A_NO.sub(" ", unicodedata.normalize("NFC", said))
    for sentence in re.split(f"(?<=[{re.escape(_ENDS)}])|(?=¿)", said):
        asks = sentence.rstrip().endswith(_QUESTION)  # "yes?" is not a yes
        for clause in re.split(r"[,:—–،、，；]", sentence):
            text, agreed = _cut(_words(clause), _YES)
            text, agreed_u = _cut(text, _U_YES)
            _, refused = _cut(text, _NO)
            words = text.replace("|", " ").split()
            alone = bool(words) and set(words) <= _ALONE and any(p in f" {' '.join(words)} " for p in _ALONE_YES)
            no = no or refused or any(p in text for p in _U_NO)
            yes = yes or (not asks and (agreed or agreed_u or alone or text.strip() in _U_ALONE))
    if yes:
        return "unclear" if no else "yes"
    return "no" if no else "unclear"
