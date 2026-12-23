"""Whether what someone said on a call is a clear yes (`quick.confirm_first`).

Word lists, not a model: whatever text a model was fed can't talk them into a yes. A yes is one
only if every word said with it is on the lists too: "OK, forget it", "yes, one moment" or "OK,
what will it delete?" are "unclear", and the user is asked again. So a word missing here costs a
repeated question, never a tool that shouldn't have run. "OK" is listed in every script, so it
works whatever language they speak.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Literal

# Count wherever they appear in a sentence that is not a question.
YES = """
yes, yeah, yep, yup, okay, ok, okey, okej, oké, go ahead, do it, please do, go for it, of course, sure thing, sounds good,
that s fine, that s right, that s correct, all right, alright, send it, run it, no problem, no worries, uh huh,
go right ahead, go ahead and do it, go ahead and do that, by all means, let s do it, let s go, i agree, approved, sounds great, works for me,
sí, sì, sip, adelante, hazlo, hágalo, de acuerdo, por supuesto, desde luego, está bien, me parece bien, puedes hacerlo, así es,
eso es, mándalo, envíalo, no hay problema, sin problema, ningún problema, claro que sí, sí puedes, me parece perfecto, endavant,
és clar que sí, d acord, fes ho, és clar, cap problema,
ados, aurrera, sim, com certeza, tá bom, está bem, tudo bem, pode ser, pode fazer, pode ir, faça isso, faz isso, sem problema, claro que sim,
pode sim, pode mandar,
oui, ouais, d accord, vas y, allez y, bien sûr, c est bon, fais le, faites le, pas de problème, pas de souci, mais oui,
bien sûr que oui, bien entendu, ça marche, ça me va,
va bene, va benissimo, d accordo, fallo, fai pure, certo che sì, nessun problema, jawohl, na klar, leg los, nur zu,
mach das, mach es, mach mal, tu das, in ordnung, einverstanden, kein problem,
jawel, ja hoor, doe maar, doe het, doe het maar, doe het nu, ga je gang, is goed, akkoord, geen probleem,
gör det, gör det nu, kör på, javisst, gjør det, gjør det nå, kjør på, gør det, gør det nu, inga problem, ikke noe problem, intet problem,
kyllä, tee se, totta kai, ei ongelmaa, zrób to, zgoda, jasne że tak, nie ma problemu, udělej to, není problém, u redu, uradi to, nema problema,
fă o, de acord, nicio problemă, igen, rendben, csináld, nem probléma, evet, tamam, sorun yok, sorun değil,
ναι, εντάξει, οκ, προχώρα, κανένα πρόβλημα, ок, окей, ага, конечно, сделай, делай, делайте, без проблем, нет проблем, не проблема,
звісно, гаразд, зроби, немає проблем, разбира се, няма проблем,
نعم, أيوه, ايوه, أيوة, ايوة, موافق, اوكي, أوكي, بالتأكيد, لا مشكلة, مفيش مشكلة, בסדר, אוקיי, אוקי, אין בעיה,
بله, آره, باشه, اوکی, مشکلی نیست, हाँ, हां, ठीक है, बिल्कुल, कर दो, ओके, कोई बात नहीं, হ্যাঁ, হ্যা, ঠিক আছে, ওকে,
ہاں, ٹھیک ہے, اوکے, oke, silakan, lanjutkan, setuju, tidak masalah, tak apa, vâng, đồng ý, làm đi, không sao,
không vấn đề gì, sige, walang problema, ndiyo, hamna shida,
그래요, 좋아요, 좋습니다, 해줘, 해 줘, 해주세요, 해 주세요, 맞아요, 맞습니다, 진행해, 진행해 주세요, 진행해주세요, 하세요, 오케이, 문제없어요
"""
# Too often something else in a longer sentence ("si" is also "if", "da" also "from the"), so with
# any other word around they are not even half a yes: "no, that's not right" stays a no.
YES_ALONE = """
ya, sure, right, fine, good, great, perfect, exactly, absolutely, definitely, correct, affirmative, confirm, i confirm, confirmed, i do,
proceed, go, go on, do that, you can, you may, aye, mhm, mm hmm, si, claro, muy bien, buena idea, molt bé,
vale, venga, dale, órale, ándale, bien, bueno, sale, tira, procede, listo, correcto, exacto,
perfecto, confirmo, lo confirmo, te lo confirmo, confirmado, afirmativo, bai, isso, muito bem, beleza, pode, perfeito, tá, vai, manda, certainement, tout à fait, parfait,
exactement, je confirme, bon, certo, procedi, perfetto, esatto, confermo, ja, jo, jep, jup, japp, jepp, klar, alles klar, genau,
gerne, gern, natürlich, mach, passt, gut, prima, goed, zeker, natuurlijk, visst, absolut, självklart, selvfølgelig, fint,
joo, juu, selvä, hyvä, tak, jasne, pewnie, dobrze, dobra, oczywiście, potwierdzam, ano, áno, jasně, dobře, dobre, naravno,
može, da, sigur, desigur, bine, persze, jó, olur, tabii, tabi, elbette, βέβαια, φυσικά, да, так, давай, давайте, хорошо, ладно,
подтверждаю, верно, добре, أكيد, اكيد, تمام, حسنا, حسنًا, ماشي, اي, طيب, כן, בטח, סבבה, קדימה, حتما, حتماً, जी, जी हाँ, ज़रूर, জি,
অবশ্যই, جی, ضرور, iya, boleh, tentu, baik, có, ừ, được, đúng, oo, opo, sawa, 네, 예, 응, 그래, 좋아, 맞아, 물론
"""
# Said with a yes, they change nothing. No word that can put it off or turn it down goes here.
FILLER = """
oh, ah, eh, um, uh, hmm, mm, well, please, thanks, thank you, thank you very much, now, right now, right away, then, both, both of them,
i want that, ask it, eso, puedes, pregúntale, pregúntaselo, envíaselo,
pues, por favor, gracias, muchas gracias, ahora mismo, las dos, los dos, ambas, ambos, si us plau, sisplau, gràcies, mesedez, eskerrik asko,
bitte, danke, danke schön, bitte schön, beide, s il te plaît, s il vous plaît, merci, merci beaucoup, les deux, grazie, grazie mille,
per favore, per piacere, tutti e due, obrigado, obrigada, as duas, os dois, alsjeblieft, alstublieft, graag, dank je, dank u, bedankt, tack,
tack så mycket, takk, vær så snill, kiitos, ole hyvä, proszę, dzięki, dziękuję, prosím, děkuji, díky, ďakujem, molim, hvala, te rog,
vă rog, mulțumesc, kérem, köszönöm, lütfen, teşekkürler, παρακαλώ, ευχαριστώ, пожалуйста, спасибо, ну, будь ласка, дякую, моля, благодаря,
من فضلك, لو سمحت, شكرا, شكرًا, תודה, בבקשה, لطفا, لطفاً, ممنون, مرسی, कृपया, धन्यवाद, शुक्रिया, ধন্যবাদ, شکریہ, tolong, terima kasih,
makasih, cảm ơn, ạ, po, salamat, tafadhali, asante, 그렇게, 감사합니다, 고마워요, 부탁해요, 부탁합니다, 부탁드립니다
"""
# "Yes, why not": not a no.
NOT_A_NO = "why not, por qué no, cómo no, porque não, por que não, pourquoi pas, perché no, warum nicht, waarom niet, почему нет"
# Any of these next to a yes makes it unclear; without one, it is a no.
NO = """
no, nope, nah, not, never, don t, dont, won t, can t, cannot, shouldn t, didn t, isn t, stop, wait, hold on, cancel, but, negative,
forget, nevermind, hang on, one second, one sec, one moment, leave it, drop it, skip, abort,
nunca, jamás, ni, tampoco, espera, espere, espérate, cancela, déjalo, olvídalo, olvídate, olvida, lo dejamos, un momento, un segundo,
pero, da igual, si eso, ahora mismo te lo confirmo, ahora mismo lo confirmo, lo confirmo ahora mismo, ez, não, nao, nem, mas, deixa, esquece, esqueça, um momento, non, ne, n, pas, jamais, attends, attendez, arrête, annule,
laisse, oublie, un instant, mais, mai, aspetta, annulla, lascia, un attimo, però,
nein, nee, nicht, kein, keine, nie, niemals, warte, stopp, vergiss, lass, aber, niet, geen, nooit, wacht, laat, vergeet, maar,
nej, nei, inte, ikke, aldrig, aldri, vänta, vent, ei, älä, odota, czekaj, ale, nemoj, čekaj, počkej, nu, stai,
nem, várj, hayır, yok, olmaz, değil, yapma, dur, bekle, όχι, μην, μη, δεν, περίμενε,
нет, не, стой, подожди, отмена, но, ні, але, зачекай, стій, недей, чакай,
لا, لأ, ليس, مش, ما, انتظر, استنى, توقف, نه, نکن, صبر, לא, אל, חכה, עצור, רגע,
नहीं, नही, मत, ना, रुको, না, নয়, نہیں, مت, tidak, jangan, nggak, enggak, gak, bukan, tunggu, không, đừng, chưa, khoan,
hindi, huwag, wag, teka, hapana, 아니, 아니요, 아니오, 아뇨, 안, 안돼, 하지, 하지마, 마세요, 잠깐, 취소, 싫어
"""
# The same, only when they are the whole clause ("para" is also "for").
NO_ALONE = """
para, pare, later, tomorrow, luego, después, mañana, depois, amanhã, plus tard, demain, dopo, domani, später, morgen, moment
"""
# Said together they put it off or turn it down, though each word alone is a yes: "ya vale" is
# "that's enough", "ya te lo confirmo" is "I'll let you know". Looked for across commas too.
PUT_OFF = "ya vale, venga ya, ya te lo confirmo, ya lo confirmo, ya te confirmo, c est bon merci"
# Written without spaces between words: looked for anywhere in the text.
UNSPACED_YES = """
好的, 好啊, 好吧, 是的, 可以, 做吧, 确认, 確認, 同意, 没问题, 沒問題, 没有问题, 沒有問題, はい, うん, ええ, お願い, いいよ, いいですよ, どうぞ, 了解, もちろん,
当然, 當然, 没错, 沒錯, 开始吧, 開始吧, 去吧,
やって, オーケー, オッケー, 問題ない, 問題ありません, ใช่, ได้, ตกลง, โอเค, เอาเลย, ไม่มีปัญหา
"""
UNSPACED_YES_ALONE = "好, 是, 对, 對, 行, 嗯, ครับ, ค่ะ"
UNSPACED_FILLER = "请, 請, 谢谢, 謝謝, 吧, 啊, 的, します, ください, 下さい, です, ですね, ね, よ, ありがとうございます, ありがとう, เลย, นะ, ขอบคุณ"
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
_YES, _NO, _PUT_OFF = _listed(YES), _listed(NO), _listed(PUT_OFF)
_YES_ALONE, _FILLER, _NO_ALONE = _listed(YES_ALONE), _listed(FILLER), _listed(NO_ALONE)
_U_YES, _U_ALONE, _U_FILLER, _U_NO = (
    [p.strip() for p in _listed(x)] for x in (UNSPACED_YES, UNSPACED_YES_ALONE, UNSPACED_FILLER, UNSPACED_NO))
_NOISE = re.compile(r"<[^<>]*>|\[[^\[\]]*\]")  # what a transcriber writes for a sound: "<noise>", "[laughs]"


def _cut(text: str, phrases: list[str]) -> tuple[str, bool]:
    """`text` without the phrases, and whether any was there. "|" keeps what was around one apart."""
    found = False
    for p in phrases:
        while p in text:
            text, found = text.replace(p, " | ", 1), True
    return text, found


def answer(said: str) -> Literal["yes", "no", "unclear"]:
    """What the user's words since a yes-or-no question amount to."""
    yes = no = more = False  # more: they said something else too
    said = _NOT_A_NO.sub(" ", _NOISE.sub(" ", unicodedata.normalize("NFC", said)))
    no = any(p in _words(said) for p in _PUT_OFF)
    for sentence in re.split(f"(?<=[{re.escape(_ENDS)}])|(?=¿)", said):
        asks = sentence.rstrip().endswith(_QUESTION)  # "yes?" is not a yes
        more = more or asks
        for clause in re.split(r"[,:—–،、，；]", sentence):
            words = _words(clause)
            text, agreed = _cut(words, _YES)
            text, agreed_u = _cut(text, _U_YES)
            no = no or words in _NO_ALONE or _cut(text, _NO)[1] or any(p in text for p in _U_NO)
            for fillers in (_FILLER, _U_FILLER):
                text, _ = _cut(text, fillers)
            text, alone = _cut(text, _YES_ALONE)
            left = text.replace("|", " ").split()
            unknown = [w for w in left if w not in _U_ALONE]
            alone = (alone or len(unknown) < len(left)) and not unknown
            more = more or bool(unknown)
            yes = yes or (not asks and (agreed or agreed_u or alone))
    if yes:
        return "unclear" if no or more else "yes"
    return "no" if no else "unclear"
