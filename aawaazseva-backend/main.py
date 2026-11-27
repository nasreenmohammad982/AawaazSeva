from fastapi import FastAPI, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from dotenv import load_dotenv
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import os
import requests
import base64
import re
import io
import secrets
import unicodedata
from pydub import AudioSegment

load_dotenv()

app = FastAPI()
_cors_origins = [
    origin.strip()
    for origin in os.getenv(
        "FRONTEND_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173,http://localhost:3000,http://127.0.0.1:3000",
    ).split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"]
)

USER_ID = os.getenv("BHASHINI_USER_ID")
UDYAT_KEY = os.getenv("BHASHINI_UDYAT_KEY")
INFERENCE_KEY = os.getenv("BHASHINI_INFERENCE_KEY")

PIPELINE_ID = "64392f96daac500b55c543cd"
CONFIG_URL = "https://meity-auth.ulcacontrib.org/ulca/apis/v0/model/getModelsPipeline"
COMPUTE_URL = "https://dhruva-api.bhashini.gov.in/services/inference/pipeline"

CONFIG_HEADERS = {"Content-Type": "application/json", "userID": USER_ID, "ulcaApiKey": UDYAT_KEY}
COMPUTE_HEADERS = {"Content-Type": "application/json", "Authorization": INFERENCE_KEY}


@app.get("/")
def home():
    return {"message": "AawaazSeva backend is running!"}


@app.get("/test-env")
def test_env():
    return {
        "user_id_loaded": USER_ID is not None,
        "udyat_key_loaded": UDYAT_KEY is not None,
        "inference_key_loaded": INFERENCE_KEY is not None,
    }


# ---------------------------------------------------------------------
# BHASHINI HELPERS
# The "config" call (find the serviceId) used to run before EVERY ASR,
# translation and TTS request. It rarely changes, so it is now cached.
# This roughly halves latency and is the main fix for choppy audio.
# ---------------------------------------------------------------------
_SERVICE_CACHE = {}


def get_service_id(task_type, source_lang, target_lang=None):
    key = (task_type, source_lang, target_lang)
    if key in _SERVICE_CACHE:
        return _SERVICE_CACHE[key]
    lang_cfg = {"sourceLanguage": source_lang}
    if target_lang:
        lang_cfg["targetLanguage"] = target_lang
    payload = {
        "pipelineTasks": [{"taskType": task_type, "config": {"language": lang_cfg}}],
        "pipelineRequestConfig": {"pipelineId": PIPELINE_ID},
    }
    r = requests.post(CONFIG_URL, headers=CONFIG_HEADERS, json=payload, timeout=15)
    service_id = r.json()["pipelineResponseConfig"][0]["config"][0]["serviceId"]
    _SERVICE_CACHE[key] = service_id
    return service_id


def to_wav_16k(audio_bytes):
    sound = AudioSegment.from_file(io.BytesIO(audio_bytes))
    sound = sound.set_frame_rate(16000).set_channels(1)
    out = io.BytesIO()
    sound.export(out, format="wav")
    return out.getvalue()


def run_asr(audio_bytes, language):
    try:
        wav = to_wav_16k(audio_bytes)
    except Exception as e:
        return {"success": False, "error": "Audio conversion failed", "details": str(e)}
    audio_b64 = base64.b64encode(wav).decode("utf-8")

    last_err = None
    for _ in range(2):
        try:
            service_id = get_service_id("asr", language)
            payload = {
                "pipelineTasks": [{
                    "taskType": "asr",
                    "config": {"language": {"sourceLanguage": language}, "serviceId": service_id,
                               "audioFormat": "wav", "samplingRate": 16000},
                }],
                "inputData": {"audio": [{"audioContent": audio_b64}]},
            }
            r = requests.post(COMPUTE_URL, headers=COMPUTE_HEADERS, json=payload, timeout=25)
            text = r.json()["pipelineResponse"][0]["output"][0]["source"]
            return {"success": True, "text": text}
        except Exception as e:
            last_err = e
            _SERVICE_CACHE.pop(("asr", language, None), None)  # maybe stale - refetch
    return {"success": False, "error": "ASR failed", "details": str(last_err)}


def translate_to_english(text, source_lang):
    if not text or source_lang == "en":
        return text
    for _ in range(2):
        try:
            service_id = get_service_id("translation", source_lang, "en")
            payload = {
                "pipelineTasks": [{
                    "taskType": "translation",
                    "config": {"language": {"sourceLanguage": source_lang, "targetLanguage": "en"},
                               "serviceId": service_id},
                }],
                "inputData": {"input": [{"source": text}]},
            }
            r = requests.post(COMPUTE_URL, headers=COMPUTE_HEADERS, json=payload, timeout=15)
            return r.json()["pipelineResponse"][0]["output"][0]["target"]
        except Exception:
            _SERVICE_CACHE.pop(("translation", source_lang, "en"), None)
    return text  # fall back to untranslated text


# ---------------------------------------------------------------------
# SPEECH TO TEXT
# (plain `def` endpoints run in FastAPI's thread pool, so one slow
#  Bhashini call no longer blocks every other request)
# ---------------------------------------------------------------------
@app.post("/speech-to-text")
def speech_to_text(audio: UploadFile = File(...), language: str = Form("te")):
    return run_asr(audio.file.read(), language)


@app.post("/speech-to-text-en")
def speech_to_text_en(audio: UploadFile = File(...), language: str = Form("te")):
    stt = run_asr(audio.file.read(), language)
    if not stt.get("success"):
        return stt
    en = translate_to_english(stt["text"], language)
    return {"success": True, "text": stt["text"], "text_en": en,
            "exit": is_exit_command(stt["text"], en)}


# ---------------------------------------------------------------------
# LANGUAGE DETECTION (unchanged)
# ---------------------------------------------------------------------
SUPPORTED_LANGUAGES = {"te", "hi", "en"}


LANG_WORDS = {
    "te": ["telugu", "telgu", "telegu", "తెలుగు", "తెలుగ", "తెలు", "తేలు", "తెలి"],
    "hi": ["hindi", "hindee", "हिन्दी", "हिंदी", "हिन्दि", "हिंद"],
    "en": ["english", "inglish", "ingleesh", "ఇంగ్లీష్", "ఇంగ్లీషు", "ఇంగ్లిష్", "इंग्लिश", "इंग्लीश", "अंग्रेज़ी", "अंग्रेजी", "angrezi"],
}
# Latin-letter sound-alikes the English recognizer produces ("Tell him", "Telu").
FUZZY_LATIN = {"te": ["telugu", "telegu", "telu"], "hi": ["hindi"], "en": ["english"]}


def _match_language(text):
    import difflib
    t = unicodedata.normalize("NFC", (text or "").lower())
    for code, words in LANG_WORDS.items():
        if any(unicodedata.normalize("NFC", w) in t for w in words):
            return code
    tokens = re.findall(r"[a-z]+", t)
    joined = "".join(tokens)
    for code, words in FUZZY_LATIN.items():
        for w in words:
            if difflib.get_close_matches(w, tokens + [joined], n=1, cutoff=0.6):
                return code
    if joined.startswith("tel"):  # "tell him", "tell you", "telling"
        return "te"
    return None


@app.post("/detect-language")
def detect_language(audio: UploadFile = File(...)):
    """Primary method: transcribe the spoken word with the Telugu, Hindi and
    English recognizers and look for the language NAME ("Telugu", "తెలుగు",
    "हिन्दी", "English"...). A single spoken word is far too short for
    acoustic language-ID, so that is only the fallback."""
    audio_bytes = audio.file.read()
    try:
        wav_b64 = base64.b64encode(to_wav_16k(audio_bytes)).decode("utf-8")
    except Exception as e:
        return {"success": False, "language": "te", "error": f"Audio conversion failed (is ffmpeg installed?): {e}"}

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = dict(zip(("te", "hi", "en"), pool.map(lambda l: run_asr(audio_bytes, l), ("te", "hi", "en"))))
    heard = {l: (r.get("text") if r.get("success") else None) for l, r in results.items()}

    votes = {}
    for text in heard.values():
        code = _match_language(text)
        if code:
            votes[code] = votes.get(code, 0) + 1
    if votes:
        return {"success": True, "language": max(votes, key=votes.get), "method": "keyword", "heard": heard}

    try:  # fallback: acoustic language-ID
        cfg = {"pipelineTasks": [{"taskType": "audio-lang-detection", "config": {}}],
               "pipelineRequestConfig": {"pipelineId": PIPELINE_ID}}
        r = requests.post(CONFIG_URL, headers=CONFIG_HEADERS, json=cfg, timeout=15)
        service_id = r.json()["pipelineResponseConfig"][0]["config"][0]["serviceId"]
        payload = {"pipelineTasks": [{"taskType": "audio-lang-detection", "config": {"serviceId": service_id}}],
                   "inputData": {"audio": [{"audioContent": wav_b64}]}}
        r = requests.post(COMPUTE_URL, headers=COMPUTE_HEADERS, json=payload, timeout=15)
        code = r.json()["pipelineResponse"][0]["output"][0]["langPrediction"][0]["langCode"]
        if code in SUPPORTED_LANGUAGES:
            return {"success": True, "language": code, "method": "lid", "heard": heard}
    except Exception:
        pass
    errs = [r.get("details") or r.get("error") for r in results.values() if not r.get("success")]
    return {"success": False, "language": "te", "heard": heard,
            "error": "Could not recognise the language" + (f" ({errs[0]})" if errs else "")}


# ---------------------------------------------------------------------
# TEXT TO SPEECH  (+ batch endpoint: ALL clips of a prompt in ONE request,
# fetched in parallel and cached, so playback has no network gaps)
# ---------------------------------------------------------------------
_TTS_CACHE = {}


def tts_one(text, language):
    text = (text or "").strip()
    if not text:
        return None
    key = (language, text)
    if key in _TTS_CACHE:
        return _TTS_CACHE[key]
    for _ in range(2):
        try:
            service_id = get_service_id("tts", language)
            payload = {
                "pipelineTasks": [{
                    "taskType": "tts",
                    "config": {"language": {"sourceLanguage": language}, "serviceId": service_id,
                               "gender": "female", "samplingRate": 22050},
                }],
                "inputData": {"input": [{"source": text}]},
            }
            r = requests.post(COMPUTE_URL, headers=COMPUTE_HEADERS, json=payload, timeout=20)
            audio = r.json()["pipelineResponse"][0]["audio"][0]["audioContent"]
            if len(_TTS_CACHE) > 600:
                _TTS_CACHE.clear()
            _TTS_CACHE[key] = audio
            return audio
        except Exception:
            _SERVICE_CACHE.pop(("tts", language, None), None)
    return None


@app.post("/text-to-speech")
def text_to_speech(text: str = Form(...), language: str = Form("en")):
    audio = tts_one(text, language)
    if audio:
        return {"success": True, "audio_base64": audio}
    return {"success": False, "error": "TTS failed"}


class TTSBatch(BaseModel):
    texts: list[str]
    language: str = "en"


@app.post("/text-to-speech-batch")
def text_to_speech_batch(body: TTSBatch):
    unique = list(dict.fromkeys(body.texts))
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = dict(zip(unique, pool.map(lambda t: tts_one(t, body.language), unique)))
    audio = [results.get(t) for t in body.texts]
    return {"success": all(audio), "audio": audio}


# ---------------------------------------------------------------------
# NUMBER HANDLING
# ---------------------------------------------------------------------
_RAW_NATIVE_DIGIT_WORDS = {
    # Telugu
    "సున్నా": "0", "సున్న": "0", "ఒకటి": "1", "ఒక్కటి": "1", "రెండు": "2", "మూడు": "3",
    "నాలుగు": "4", "ఐదు": "5", "అయిదు": "5", "ఆరు": "6", "ఏడు": "7", "ఎనిమిది": "8", "తొమ్మిది": "9",
    # Hindi
    "शून्य": "0", "जीरो": "0", "ज़ीरो": "0", "एक": "1", "दो": "2", "तीन": "3", "चार": "4",
    "पांच": "5", "पाँच": "5", "छह": "6", "छः": "6", "छे": "6", "सात": "7", "आठ": "8", "नौ": "9",
}
NATIVE_DIGIT_WORDS = {unicodedata.normalize("NFC", k): v for k, v in _RAW_NATIVE_DIGIT_WORDS.items()}

SINGLE_DIGIT_WORDS = {
    "zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
    "six": "6", "seven": "7", "eight": "8", "nine": "9",
    # common ASR mishearings
    "to": "2", "too": "2", "for": "4", "fore": "4", "ate": "8", "won": "1",
}
NUMBER_WORDS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
    "seven": "7", "eight": "8", "nine": "9", "ten": "10", "eleven": "11", "twelve": "12",
    "thirteen": "13", "fourteen": "14", "fifteen": "15", "sixteen": "16", "seventeen": "17",
    "eighteen": "18", "nineteen": "19", "twenty": "20", "thirty": "30", "forty": "40",
    "fifty": "50", "sixty": "60", "seventy": "70", "eighty": "80", "ninety": "90",
    "hundred": "100", "thousand": "1000",
}
PUNCTUATION_WORDS = {"dash": "-", "hyphen": "-", "minus": "-", "slash": "/", "comma": ","}


def _clean_token(tok):
    return unicodedata.normalize("NFC", tok.strip(".,;:!?\"'()"))


def native_digits_from_speech(text):
    """Digits from Telugu/Hindi digit words AND any numerals (Latin, Telugu or
    Devanagari digit characters) already present in the recognized speech."""
    if not text:
        return ""
    out = []
    for tok in re.findall(r"\S+", unicodedata.normalize("NFC", text)):
        clean = _clean_token(tok)
        if clean in NATIVE_DIGIT_WORDS:
            out.append(NATIVE_DIGIT_WORDS[clean])
        elif clean and all(unicodedata.category(c) == "Nd" for c in clean):
            out.extend(str(unicodedata.digit(c)) for c in clean)
    return "".join(out)


def words_to_digits(text):
    tokens = re.findall(r"[a-zA-Z0-9]+", (text or "").lower())
    digits, i = [], 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.isdigit():
            digits.extend(list(tok))
        elif tok in ("double", "triple") and i + 1 < len(tokens) and tokens[i + 1] in SINGLE_DIGIT_WORDS:
            digits.extend([SINGLE_DIGIT_WORDS[tokens[i + 1]]] * (2 if tok == "double" else 3))
            i += 1
        elif tok in SINGLE_DIGIT_WORDS:
            digits.append(SINGLE_DIGIT_WORDS[tok])
        i += 1
    return "".join(digits)


def choose_digits(raw, en, lens):
    """Three independent readings of the same speech; return the one whose
    length matches what the field expects (a bad translation can no longer
    ruin a correctly-heard number)."""
    cands = [c for c in (native_digits_from_speech(raw), words_to_digits(en), words_to_digits(raw)) if c]
    if not cands:
        return ""
    for c in cands:
        if len(c) in lens:
            return c
    return min(cands, key=lambda c: min(abs(len(c) - l) for l in lens))


def native_digitize(text):
    """Keep the user's own words, but turn spoken digit words into digits."""
    out = []
    for tok in (text or "").split():
        clean = _clean_token(tok)
        out.append(NATIVE_DIGIT_WORDS.get(clean, tok))
    return " ".join(out)


def normalize_numbers_in_text(text):
    if not text:
        return text
    result = []
    for w in text.split():
        clean = re.sub(r"[^a-zA-Z]", "", w.lower())
        if clean in NUMBER_WORDS:
            result.append(NUMBER_WORDS[clean])
        elif clean in PUNCTUATION_WORDS:
            result.append(PUNCTUATION_WORDS[clean])
        else:
            result.append(w)
    joined = " ".join(result)
    joined = re.sub(r"\s*([\-/])\s*", r"\1", joined)
    return re.sub(r"\s+,", ",", joined)


MONTH_NAME_TO_NUM = {
    "january": "01", "jan": "01", "february": "02", "feb": "02", "march": "03", "mar": "03",
    "april": "04", "apr": "04", "may": "05", "june": "06", "jun": "06", "july": "07", "jul": "07",
    "august": "08", "aug": "08", "september": "09", "sep": "09", "sept": "09", "october": "10",
    "oct": "10", "november": "11", "nov": "11", "december": "12", "dec": "12",
}


def extract_date_with_month_name(text):
    t = (text or "").lower()
    mp = "|".join(sorted(MONTH_NAME_TO_NUM, key=len, reverse=True))
    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(" + mp + r")[,]?\s+(\d{4})\b", t)
    if m:
        d, mon, y = m.groups()
        return f"{int(d):02d}{MONTH_NAME_TO_NUM[mon]}{y}"
    m = re.search(r"\b(" + mp + r")\s+(\d{1,2})(?:st|nd|rd|th)?[,]?\s+(\d{4})\b", t)
    if m:
        mon, d, y = m.groups()
        return f"{int(d):02d}{MONTH_NAME_TO_NUM[mon]}{y}"
    return None


def format_date_digits(d):
    if len(d) == 8:
        return f"{d[0:2]}/{d[2:4]}/{d[4:8]}"
    if len(d) == 6:
        return f"{d[0:2]}/{d[2:4]}/{d[4:6]}"
    return d


def valid_date_digits(d):
    """Validate a real calendar date, not just day/month ranges."""
    try:
        if len(d) == 8:
            parsed = datetime.strptime(d, "%d%m%Y")
        elif len(d) == 6:
            parsed = datetime.strptime(d, "%d%m%y")
        else:
            return False
        return datetime(1900, 1, 1) <= parsed <= datetime.now()
    except ValueError:
        return False


def parse_dob(raw, en):
    """
    Parse dates strictly as DD/MM/YYYY.

    Do not accept six-digit dates (DDMMYY): speech recognition can drop
    digits from a spoken four-digit year and accidentally turn a date such
    as 18/05/2005 into 18/02/00. Prefer the English transcription when it
    contains the complete eight digits, then try the original-language
    transcription and explicit month-name dates.
    """
    candidates = []
    for source in (en or "", raw or ""):
        # Spoken English digit words, literal digits, and native-language digits.
        for candidate in (
            words_to_digits(source),
            native_digits_from_speech(source),
        ):
            if candidate and candidate not in candidates:
                candidates.append(candidate)

        # Preserve explicit numeric date groups, including slash/dash formats.
        for match in re.finditer(r"(?<!\d)(\d{1,2})[./-](\d{1,2})[./-](\d{4})(?!\d)", source):
            day, month, year = match.groups()
            candidate = f"{int(day):02d}{int(month):02d}{year}"
            if candidate not in candidates:
                candidates.append(candidate)

    # Only a complete four-digit year is accepted.
    for candidate in candidates:
        if len(candidate) == 8 and valid_date_digits(candidate):
            return format_date_digits(candidate), True

    for source in (en or "", raw or ""):
        named = extract_date_with_month_name(source)
        if named and valid_date_digits(named):
            return format_date_digits(named), True

    # Return the best available digits for the UI/debug transcript, but mark invalid.
    eight_digit_candidate = next((c for c in candidates if len(c) == 8), "")
    return (eight_digit_candidate or (candidates[0] if candidates else raw)), False


NAME_PREFIX = re.compile(r"^(my name is|my name|name is|i am|i'm|this is|it is|it's)\s+", re.I)


def clean_name(text):
    t = NAME_PREFIX.sub("", (text or "").strip(" .,:;"))
    t = re.sub(r"[.,;:!?]", "", t).strip()
    return " ".join(w.capitalize() if w.isascii() else w for w in t.split())


# ---------------------------------------------------------------------
# FIELD SPECS - every field a form can ask for, and HOW its answer is read:
#   name / text / address  -> words
#   date                   -> DD/MM/YYYY
#   digits                 -> exact digit count (Aadhaar 12, mobile 10, PIN 6...)
#   amount                 -> "1 lakh 20 thousand" or digits -> 1,20,000
#   count                  -> small whole number within min..max
#   choice                 -> one of a fixed list (gender, category, ...)
# ---------------------------------------------------------------------
_NAMES = ["name", "father_name", "mother_name", "head_name", "child_name", "deceased_name", "husband_name", "wife_name", "nominee_name"]
FIELD_SPECS = {k: {"type": "name"} for k in _NAMES}
FIELD_SPECS.update({
    "date_of_birth": {"type": "date"}, "date_of_death": {"type": "date"}, "date_of_marriage": {"type": "date"},
    "address": {"type": "address"},
    "place_of_birth": {"type": "text"}, "place_of_death": {"type": "text"}, "place_of_marriage": {"type": "text"},
    "occupation": {"type": "text"}, "caste_name": {"type": "text"},
    # Strict identity/contact formats
    "aadhaar_number": {"type": "digits", "lens": (12,), "first": "23456789"},
    "pan_number": {"type": "identity_code", "pattern": r"[A-Z]{5}[0-9]{4}[A-Z]"},
    "epic_number": {"type": "identity_code", "pattern": r"[A-Z]{3}[0-9]{7}"},
    # State ration-card identifiers differ; validate a conservative alphanumeric form,
    # while leaving the exact state-specific format to the issuing portal.
    "ration_card_number": {"type": "identity_code", "pattern": r"[A-Z0-9]{6,20}"},
    "mobile_number": {"type": "digits", "lens": (10,), "first": "6789"},
    "pincode": {"type": "digits", "lens": (6,), "first": "123456789"},
    # Bank account lengths vary by bank; this accepts only 9–18 digits.
    "bank_account_number": {"type": "digits", "lens": tuple(range(9, 19))},
    # Numeric values and ranges
    "annual_income": {"type": "amount"},
    "family_members": {"type": "count", "min": 1, "max": 40},
    "age_at_death": {"type": "count", "min": 0, "max": 120},
    "years_of_residence": {"type": "count", "min": 0, "max": 100},
    "disability_percent": {"type": "count", "min": 1, "max": 100},
    "land_area": {"type": "count", "min": 0, "max": 1000000},
    "marks_percent": {"type": "count", "min": 0, "max": 100},
    "load_required": {"type": "count", "min": 1, "max": 200},
})
for _k in ("gender", "caste_category", "marital_status", "pension_type", "disability_type", "license_class", "qualification"):
    FIELD_SPECS[_k] = {"type": "choice"}

FIELD_VALIDATION_MESSAGES = {
    "aadhaar_number": "Aadhaar must contain exactly 12 digits. Letters and symbols are not allowed.",
    "pan_number": "PAN must contain exactly 10 characters: 5 letters, 4 digits, and 1 letter (example: ABCDE1234F).",
    "epic_number": "Voter ID (EPIC) must contain exactly 10 characters: 3 letters followed by 7 digits (example: ABC1234567).",
    "ration_card_number": "Ration card number must contain 6 to 20 letters or digits. The exact format varies by state; check the printed card.",
    "mobile_number": "Mobile number must contain exactly 10 digits and start with 6, 7, 8, or 9.",
    "pincode": "PIN code must contain exactly 6 digits. Letters and symbols are not allowed.",
    "bank_account_number": "Bank account number must contain 9 to 18 digits only.",
    "date_of_birth": "Enter a valid date in DD/MM/YYYY format. Impossible or future dates are not accepted.",
    "date_of_death": "Enter a valid date in DD/MM/YYYY format. Impossible or future dates are not accepted.",
    "date_of_marriage": "Enter a valid date in DD/MM/YYYY format. Impossible or future dates are not accepted.",
    "annual_income": "Enter a positive income amount.",
    "family_members": "Enter a whole number from 1 to 40.",
    "age_at_death": "Enter a whole number from 0 to 120.",
    "years_of_residence": "Enter a whole number from 0 to 100.",
    "disability_percent": "Enter a whole number from 1 to 100.",
    "land_area": "Enter a non-negative land area value.",
    "marks_percent": "Enter a whole number from 0 to 100.",
    "load_required": "Enter a whole number from 1 to 200.",
    "name": "Please say a name using letters only. Numbers and symbols are not accepted.",
    "father_name": "Please say a name using letters only. Numbers and symbols are not accepted.",
    "mother_name": "Please say a name using letters only. Numbers and symbols are not accepted.",
    "head_name": "Please say a name using letters only. Numbers and symbols are not accepted.",
    "child_name": "Please say a name using letters only. Numbers and symbols are not accepted.",
    "deceased_name": "Please say a name using letters only. Numbers and symbols are not accepted.",
    "husband_name": "Please say a name using letters only. Numbers and symbols are not accepted.",
    "wife_name": "Please say a name using letters only. Numbers and symbols are not accepted.",
    "nominee_name": "Please say a name using letters only. Numbers and symbols are not accepted.",
}

# (English value, keywords [ASCII = whole word, other scripts = substring], native spoken labels)
# Order matters: most specific first ("female" before "male", "post graduate" before "graduate").
CHOICES = {
    "gender": [
        ("Female", ["female", "woman", "lady", "girl", "mahila", "స్త్రీ", "మహిళ", "स्त्री", "महिला", "औरत"], {"te": "స్త్రీ", "hi": "महिला"}),
        ("Male", ["male", "man", "boy", "purush", "పురుష", "पुरुष", "आदमी"], {"te": "పురుషుడు", "hi": "पुरुष"}),
        ("Other", ["other", "transgender", "third gender", "ఇతర", "अन्य"], {"te": "ఇతరులు", "hi": "अन्य"}),
    ],
    "caste_category": [
        ("SC", ["sc", "scheduled caste", "schedule caste", "ఎస్సీ", "एससी", "एस सी"], {"te": "ఎస్సీ", "hi": "एस सी"}),
        ("ST", ["st", "scheduled tribe", "schedule tribe", "ఎస్టీ", "एसटी", "एस टी"], {"te": "ఎస్టీ", "hi": "एस टी"}),
        ("BC", ["bc", "obc", "backward", "బీసీ", "ఓబీసీ", "बीसी", "ओबीसी", "बी सी"], {"te": "బీసీ", "hi": "बी सी"}),
        ("OC", ["oc", "general", "open category", "ఓసీ", "జనరల్", "ओसी", "जनरल", "ओ सी"], {"te": "ఓసీ", "hi": "ओ सी"}),
    ],
    "marital_status": [
        ("Single", ["single", "unmarried", "never married", "అవివాహిత", "अविवाहित"], {"te": "అవివాహితులు", "hi": "अविवाहित"}),
        ("Married", ["married", "వివాహిత", "विवाहित"], {"te": "వివాహితులు", "hi": "विवाहित"}),
        ("Divorced", ["divorced", "divorcee", "విడాకుల", "తలాక్", "तलाक"], {"te": "విడాకులు తీసుకున్నవారు", "hi": "तलाकशुदा"}),
        ("Widowed", ["widowed", "widow", "widower", "వితంతు", "विधवा", "विधुर"], {"te": "వితంతువు", "hi": "विधवा"}),
    ],
    "pension_type": [
        ("Old Age", ["old age", "oldage", "elderly", "senior", "వృద్ధాప్య", "వృద్ధ", "वृद्ध", "बुजुर्ग"], {"te": "వృద్ధాప్య పింఛను", "hi": "वृद्धावस्था पेंशन"}),
        ("Widow", ["widow", "వితంతు", "विधवा"], {"te": "వితంతు పింఛను", "hi": "विधवा पेंशन"}),
        ("Disability", ["disability", "disabled", "handicap", "వికలాంగ", "दिव्यांग", "विकलांग"], {"te": "వికలాంగ పింఛను", "hi": "विकलांग पेंशन"}),
    ],
    "disability_type": [
        ("Visual", ["visual", "vision", "blind", "eye", "అంధ", "దృష్టి", "दृष्टि", "अंध"], {"te": "దృష్టి లోపం", "hi": "दृष्टि दोष"}),
        ("Hearing", ["hearing", "deaf", "ear", "వినికిడి", "చెవిటి", "श्रवण", "बधिर"], {"te": "వినికిడి లోపం", "hi": "श्रवण दोष"}),
        ("Locomotor", ["locomotor", "movement", "walking", "leg", "limb", "physical", "orthopedic", "కదలిక", "కాలు", "चलन", "पैर", "शारीरिक"], {"te": "కదలిక లోపం", "hi": "चलन दोष"}),
        ("Intellectual", ["intellectual", "mental", "mentally", "మానసిక", "बौद्धिक", "मानसिक"], {"te": "మానసిక వైకల్యం", "hi": "बौद्धिक अक्षमता"}),
        ("Other", ["other", "ఇతర", "अन्य"], {"te": "ఇతర", "hi": "अन्य"}),
    ],
    "license_class": [
        ("Both", ["both", "రెండూ", "రెండు", "दोनों"], {"te": "రెండూ", "hi": "दोनों"}),
        ("Two Wheeler", ["two wheeler", "2 wheeler", "bike", "scooter", "motorcycle", "టూ వీలర్", "बाइक", "दोपहिया"], {"te": "టూ వీలర్", "hi": "दोपहिया"}),
        ("Car", ["car", "four wheeler", "light motor", "lmv", "కారు", "कार"], {"te": "కారు", "hi": "कार"}),
    ],
    "qualification": [
        ("Post Graduate", ["post graduate", "postgraduate", "masters", "master", "pg", "m tech", "mba", "స్నాతకోత్తర", "పోస్ట్", "स्नातकोत्तर"], {"te": "పోస్ట్ గ్రాడ్యుయేట్", "hi": "स्नातकोत्तर"}),
        ("Graduate", ["graduate", "graduation", "degree", "bachelor", "b tech", "btech", "డిగ్రీ", "स्नातक"], {"te": "డిగ్రీ", "hi": "स्नातक"}),
        ("Diploma", ["diploma", "polytechnic", "డిప్లొమా", "डिप्लोमा"], {"te": "డిప్లొమా", "hi": "डिप्लोमा"}),
        ("Intermediate", ["intermediate", "12th", "twelfth", "inter", "plus two", "ఇంటర్", "इंटर", "बारहवीं"], {"te": "ఇంటర్మీడియట్", "hi": "इंटरमीडिएट"}),
        ("10th Class", ["10th", "tenth", "ssc", "matric", "పదో", "దశమ", "दसवीं"], {"te": "పదో తరగతి", "hi": "दसवीं"}),
    ],
}


def match_choice(field, text):
    t = unicodedata.normalize("NFC", (text or "").lower())
    for label, kws, native in CHOICES[field]:
        for k in kws:
            k = unicodedata.normalize("NFC", k)
            if k.isascii():
                if re.search(r"\b" + re.escape(k) + r"\b", t):
                    return label, native
            elif k in t:
                return label, native
    return None


_SMALL = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_SMALL.update({"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90})
_MULT = {"thousand": 1000, "lakh": 100000, "lakhs": 100000, "lac": 100000, "lacs": 100000, "crore": 10000000, "crores": 10000000}


def words_to_number(text):
    """'one lakh twenty thousand' / '50 thousand' / '1,20,000' / 'one two zero zero zero zero'."""
    toks = re.findall(r"[a-z]+|\d[\d,]*", (text or "").lower())
    toks = [t for t in toks if t[0].isdigit() or t in _SMALL or t in _MULT or t == "hundred"]
    if not toks:
        return None
    if len(toks) >= 3 and all((t.isdigit() and len(t) == 1) or (t in _SMALL and _SMALL[t] < 10) for t in toks):
        return int("".join(t if t.isdigit() else str(_SMALL[t]) for t in toks))  # digit-by-digit
    total = cur = 0
    for t in toks:
        if t[0].isdigit():
            cur += int(t.replace(",", "") or 0)
        elif t in _SMALL:
            cur += _SMALL[t]
        elif t == "hundred":
            cur = (cur or 1) * 100
        else:
            total += (cur or 1) * _MULT[t]
            cur = 0
    return total + cur


def indian_format(n):
    s = str(int(n))
    if len(s) <= 3:
        return s
    head, tail = s[:-3], s[-3:]
    return re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", head) + "," + tail


def clean_text(text):
    t = re.sub(r"[.,;:!?]+$", "", (text or "").strip())
    return " ".join(w.capitalize() if w.isascii() else w for w in t.split())


def parse_number(raw, en):
    n = words_to_number(en)
    if n is None:
        d = native_digits_from_speech(raw)
        n = int(d) if d else None
    return n



def normalize_identity_code(raw, en, pattern):
    """Extract a spoken PAN/EPIC code without guessing missing characters."""
    texts = [raw or "", en or ""]
    candidates = []
    for text in texts:
        upper = unicodedata.normalize("NFKC", text).upper()
        compact = re.sub(r"[^A-Z0-9]", "", upper)
        candidates.extend(re.findall(r"[A-Z0-9]+", compact))
        # Support dictated characters and English digit words:
        # "A B C 1 2 3" or "A B C one two three".
        tokens = re.findall(r"[A-Z]+|[0-9]+", upper)
        dictated = []
        for token in tokens:
            if token.isdigit():
                dictated.append(token)
            elif len(token) == 1:
                dictated.append(token)
            elif token.lower() in SINGLE_DIGIT_WORDS:
                dictated.append(SINGLE_DIGIT_WORDS[token.lower()])
        if dictated:
            candidates.append("".join(dictated))
    rx = re.compile(rf"(?<![A-Z0-9])(?:{pattern})(?![A-Z0-9])")
    for candidate in candidates:
        match = rx.search(candidate)
        if match:
            return match.group(0)
    # Match only a complete code token in the original utterance. Do not
    # accept a valid-looking substring embedded in a longer incorrect ID.
    for text in texts:
        upper = unicodedata.normalize("NFKC", text).upper()
        match = rx.search(upper)
        if match:
            return match.group(0)
    return ""


def normalize_ration_card_number(raw, en):
    """Extract a state-specific ration-card token without swallowing its label."""
    ignored = {"RATION", "CARD", "NUMBER", "MY", "THE", "IS", "IT", "THIS", "PLEASE", "NO"}
    for text in (raw or "", en or ""):
        tokens = re.findall(r"[A-Z0-9]+", unicodedata.normalize("NFKC", text).upper())
        useful = [t for t in tokens if t not in ignored]
        candidate = "".join(useful)
        if 6 <= len(candidate) <= 20 and any(ch.isdigit() for ch in candidate) and re.fullmatch(r"[A-Z0-9]+", candidate):
            return candidate
    return ""


def has_unexpected_latin_words(raw, en, field):
    """Reject alphabetic junk in numeric-only ID fields while allowing normal
    spoken fillers and the field name itself (for example, 'my Aadhaar is...')."""
    allowed = set(SINGLE_DIGIT_WORDS) | set(NUMBER_WORDS) | {
        "my", "the", "is", "number", "no", "please", "digits", "digit",
        "aadhaar", "aadhar", "adhar", "adhaar", "mobile", "phone",
        "pin", "code", "pincode", "postal", "zip", "bank", "account",
        "of", "and", "it", "this", "here", "okay", "ok",
        "rupee", "rupees", "lakh", "lakhs", "crore", "crores",
        "income", "amount", "family", "members", "age", "years",
        "residence", "percent", "percentage", "marks", "load", "area",
    }
    for text in (raw or "", en or ""):
        for token in re.findall(r"[A-Za-z]+", text.lower()):
            if token not in allowed:
                return True
    return False


def _parse_field(field, spec, raw, en, language):
    """Turn what was heard into (value, valid, spoken) for one field."""
    kind = spec["type"]
    native_ok = language != "en"
    spoken, valid = None, True

    if kind == "digits":
        lens = spec["lens"]
        value = choose_digits(raw, en, lens)
        valid = (
            bool(value)
            and len(value) in lens
            and (not spec.get("first") or value[0] in spec["first"])
            and not has_unexpected_latin_words(raw, en, field)
        )
        value = value or raw
    elif kind == "identity_code":
        if field == "ration_card_number":
            value = normalize_ration_card_number(raw, en)
        else:
            value = normalize_identity_code(raw, en, spec["pattern"])
        valid = bool(value)
        spoken = value
    elif kind == "date":
        value, valid = parse_dob(raw, en)
        if valid and field == "date_of_birth":
            pass
    elif kind == "amount":
        n = parse_number(raw, en)
        valid = n is not None and n > 0 and not has_unexpected_latin_words(raw, en, field)
        value = indian_format(n) if valid else (raw or "")
    elif kind == "count":
        n = parse_number(raw, en)
        valid = n is not None and spec["min"] <= n <= spec["max"] and not has_unexpected_latin_words(raw, en, field)
        value = str(n) if valid else (raw or "")
    elif kind == "choice":
        hit = match_choice(field, f"{en} {raw}")
        valid = hit is not None
        value = hit[0] if hit else raw
        if hit:
            spoken = hit[1].get(language, hit[0]) if native_ok else hit[0]
    elif kind == "name":
        value = clean_name(en)
        # Names can contain Unicode letters, spaces, initials, apostrophes and hyphens.
        valid = bool(value) and all(ch.isalpha() or ch.isspace() or ch in ".'’-" for ch in value)
        spoken = native_digitize(raw) if native_ok else value
    elif kind == "address":
        value = normalize_numbers_in_text(en)
        valid = bool(value)
        spoken = native_digitize(raw) if native_ok else value
    else:  # text
        value = clean_text(en)
        valid = bool(value)
        spoken = native_digitize(raw) if native_ok else value

    return value, valid, (spoken or value)


@app.post("/fill-field")
def fill_field(audio: UploadFile = File(...), field: str = Form(...), language: str = Form("te")):
    data = audio.file.read()
    stt = run_asr(data, language)
    if not stt.get("success"):
        return {"success": False, "stage": "speech-to-text", "details": stt}

    raw = (stt["text"] or "").strip()
    en = translate_to_english(raw, language).strip()
    if is_exit_command(raw, en):
        return {"success": True, "exit": True, "recognized_text": raw, "text_en": en}
    spec = FIELD_SPECS.get(field, {"type": "text"})
    value, valid, spoken = _parse_field(field, spec, raw, en, language)

    # The person may answer in ENGLISH even though Telugu/Hindi is selected.
    # If the selected-language reading is not valid, listen to the SAME audio as English.
    heard_english = False
    if not valid and language != "en":
        stt_en = run_asr(data, "en")
        raw_e = (stt_en.get("text") or "").strip() if stt_en.get("success") else ""
        if raw_e:
            if is_exit_command(raw_e, raw_e):
                return {"success": True, "exit": True, "recognized_text": raw_e, "text_en": raw_e}
            v2, ok2, s2 = _parse_field(field, spec, raw_e, raw_e, language)
            if ok2:
                value, valid, spoken = v2, True, s2
                raw, en = raw_e, raw_e
                heard_english = True

    return {"success": True, "recognized_text": raw, "text_en": en, "field": field,
            "value": value, "spoken": spoken or value, "valid": valid, "heard_english": heard_english,
            "validation_error": (FIELD_VALIDATION_MESSAGES.get(field) or ("Please choose one of the listed options." if spec.get("type") == "choice" else None)) if not valid else None}


# ---------------------------------------------------------------------
# CONFIRM / CHANGE  (whole-word matching: "no" no longer fires on
# "know"/"now", and a bare field name like "address" means "change it")
# ---------------------------------------------------------------------
YES_RE = re.compile(r"\b(yes|yeah|yep|yup|ya|ok|okay|okey|o k|correct|right|submit|submitted|summit|sure|confirm|confirmed|proceed|fine|good|perfect|continue|go ahead|all good|done)\b")
CHANGE_RE = re.compile(r"\b(no|nope|nah|not|wrong|change|changes|incorrect|mistake|edit|modify|redo)\b")

# Telugu / Hindi words, matched on the ORIGINAL speech so a bad translation
# can't lose a command. Tokens of 4+ characters also match as a prefix.
YES_NATIVE = ["సరే", "అవును", "ఓకే", "ఒకే", "సబ్మిట్", "సమర్పించు", "సమర్పించండి", "కరెక్ట్", "సరైనది", "హా",
              "హా", "సరి", "అలాగే", "సబ్మిట్", 
              "हाँ", "हां", "जी", "ठीक", "सही", "ओके", "सबमिट", "जमा", "कन्फर्म", "चलो", "भेज"]
CHANGE_NATIVE = ["కాదు", "తప్పు", "మార్చ", "లేదు", "వద్దు", "नहीं", "नही", "गलत", "बदल", "बदलो", "बदलना"]
EXIT_NATIVE = ["లాగ్", "లాగౌట్", "లాగవుట్", "ఎగ్జిట్", "నిష్క్రమ", "ముగించ", "చాలు", "బయటకు", "అయిపోయింది", "ఆపు",
               "लॉगआउट", "लॉग", "लोग", "एग्जिट", "एग्ज़िट", "बाहर", "बंद", "समाप्त", "खत्म", "बस", "रुको", "धन्यवाद", "बाय"]
PRINT_NATIVE = ["ప్రింట్", "ప్రింటు", "ప్రిన్ట్", "प्रिंट", "प्रिन्ट", "पिंट"]
NATIVE_FIELD_WORDS = {
    "address": ["చిరునామా", "पता"], "name": ["పేరు", "नाम"], "date_of_birth": ["పుట్టిన", "జన్మ", "जन्म"],
    "aadhaar_number": ["ఆధార్", "आधार"], "mobile_number": ["మొబైల్", "ఫోన్", "मोबाइल", "फोन"],
    "gender": ["లింగం", "लिंग"], "pincode": ["పిన్", "पिन"],
}
PRINT_EN = re.compile(r"\b(print|prints|printout|printing|pint)\b")
EXIT_EN = re.compile(r"\b(finish|finished|done|end|stop|exit|exist|close|logout|log out|log off|logoff|log|sign out|signout|quit|bye|complete|leave|no|nope|thanks|thank you)\b")


def _norm(t):
    return re.sub(r"[^a-z0-9\s]", " ", (t or "").lower())


def native_has(raw, words):
    toks = [unicodedata.normalize("NFC", x) for x in re.split(r"[\s.,;:!?\-\"'()]+", raw or "") if x]
    for w in words:
        w = unicodedata.normalize("NFC", w)
        for tk in toks:
            if tk == w or (len(w) >= 4 and tk.startswith(w)):
                return True
    return False


# ---------------------------------------------------------------------
# EXIT AT ANY STEP: "logout", "exit", "quit", "cancel", "bye" ...
# Only SHORT utterances count, so a long address/name that happens to
# contain one of these words never ends the session by accident.
# ---------------------------------------------------------------------
STRICT_EXIT_EN = re.compile(r"\b(log ?out|log off|logoff|sign ?out|exit|quit|cancel|bye|goodbye|good bye)\b")
STRICT_EXIT_NATIVE = ["లాగ్", "లాగౌట్", "లాగవుట్", "ఎగ్జిట్", "నిష్క్రమ", "ఎగ్జిట్",
                      "लॉगआउट", "लॉग", "एग्जिट", "एग्ज़िट", "बाय"]


def is_exit_command(raw, en):
    raw = raw or ""
    en_n = _norm(en)
    n_raw = len(raw.split())
    n_en = len(en_n.split())
    if min(n_raw or 99, n_en or 99) > 4:
        return False
    if STRICT_EXIT_EN.search(en_n + " " + _norm(raw)):
        return True
    if native_has(raw, STRICT_EXIT_NATIVE):
        return True
    # speech engines often hear "exit" as "exist" - only trust it in a 1-3 word reply
    if min(n_raw or 99, n_en or 99) <= 3 and re.search(r"\bexist\b", en_n + " " + _norm(raw)):
        return True
    return False


# Most specific first. Only fields the current form actually has are considered
# (the frontend sends them as `allowed`), so "father" can't hit a form without it.
FIELD_NAME_KEYWORDS = [
    ("mobile_number", ["mobile", "phone", "cell"]),
    ("aadhaar_number", ["aadhaar", "aadhar", "adhar", "adhaar"]),
    ("pincode", ["pincode", "pin code", "pin", "postal", "zip"]),
    ("bank_account_number", ["bank", "account"]),
    ("annual_income", ["income", "salary", "earning"]),
    ("family_members", ["family members", "members", "family"]),
    ("years_of_residence", ["years", "residence", "residing"]),
    ("age_at_death", ["age"]),
    ("disability_percent", ["percent", "percentage"]),
    ("disability_type", ["disability", "type of disability"]),
    ("place_of_birth", ["place of birth", "birth place", "hospital"]),
    ("place_of_death", ["place of death", "death place"]),
    ("place_of_marriage", ["place of marriage", "marriage place"]),
    ("date_of_marriage", ["date of marriage", "marriage date"]),
    ("date_of_death", ["date of death", "death", "died"]),
    ("date_of_birth", ["date of birth", "dob", "birth", "born", "date"]),
    ("deceased_name", ["deceased"]),
    ("child_name", ["child", "baby", "newborn"]),
    ("head_name", ["head"]),
    ("husband_name", ["husband"]),
    ("wife_name", ["wife"]),
    ("father_name", ["father"]),
    ("mother_name", ["mother"]),
    ("caste_category", ["category"]),
    ("caste_name", ["caste"]),
    ("gender", ["gender", "sex"]),
    ("occupation", ["occupation", "job", "profession"]),
    ("marital_status", ["marital", "married", "single"]),
    ("pension_type", ["pension"]),
    ("license_class", ["license", "licence", "class", "vehicle"]),
    ("qualification", ["qualification", "education"]),
    ("address", ["address"]),
    ("name", ["name"]),
]


def detect_field_name(text, allowed=None):
    for field, kws in FIELD_NAME_KEYWORDS:
        if allowed and field not in allowed:
            continue
        if any(k in text for k in kws):
            return field
    return None


@app.post("/confirm-form")
def confirm_form(response_text: str = Form(...), language: str = Form("en"),
                 allowed: str = Form(""), raw_text: str = Form("")):
    t = _norm(translate_to_english(response_text, language)) + " " + _norm(raw_text)
    allowed_list = [a for a in allowed.split(",") if a]
    if is_exit_command(raw_text, response_text):
        return {"decision": "exit", "action": "exit"}
    field = detect_field_name(t, allowed_list)
    if not field:
        for f, words in NATIVE_FIELD_WORDS.items():
            if (not allowed_list or f in allowed_list) and native_has(raw_text, words):
                field = f
                break
    change = bool(CHANGE_RE.search(t)) or native_has(raw_text, CHANGE_NATIVE)
    yes = bool(YES_RE.search(t)) or native_has(raw_text, YES_NATIVE)
    if change:
        if field:
            return {"decision": "change", "action": "ask_correction", "field": field}
        return {"decision": "no", "action": "ask_which_field"}
    if yes:
        return {"decision": "yes", "action": "submit_form"}
    if field:  # user just said "address" / "father name" etc.
        return {"decision": "change", "action": "ask_correction", "field": field}
    return {"decision": "unclear", "action": "repeat_question"}


@app.post("/final-command")
def final_command(audio: UploadFile = File(...), language: str = Form("te")):
    """After submission: 'print' or 'exit/log out'. Checks the English
    translation AND the original Telugu/Hindi words."""
    stt = run_asr(audio.file.read(), language)
    if not stt.get("success"):
        return {"success": False, "command": None}
    raw = stt["text"]
    en = translate_to_english(raw, language)
    t = _norm(en) + " " + _norm(raw)
    command = None
    if PRINT_EN.search(t) or native_has(raw, PRINT_NATIVE):
        command = "print"
    elif EXIT_EN.search(t) or native_has(raw, EXIT_NATIVE):
        command = "exit"
    return {"success": True, "command": command, "text": raw, "text_en": en}


# ---------------------------------------------------------------------
# SUBMISSION (reference id is now digits only so it can be read aloud clearly)
# ---------------------------------------------------------------------
# Required fields mirror the 22 forms exposed by the current App.jsx.
# Aadhaar Update is dynamic: Aadhaar number + exactly one selected update field.
FORM_REQUIRED_FIELDS = {
    "pan_card": ["name", "father_name", "date_of_birth", "gender", "address", "pincode", "aadhaar_number", "mobile_number"],
    "pan_correction": ["pan_number", "name", "father_name", "date_of_birth", "correction_details", "address", "pincode", "aadhaar_number", "mobile_number"],
    "voter_id": ["name", "father_name", "date_of_birth", "gender", "address", "pincode", "aadhaar_number", "mobile_number"],
    "voter_correction": ["epic_number", "name", "father_name", "date_of_birth", "correction_details", "address", "pincode", "mobile_number"],
    "passport": ["name", "father_name", "mother_name", "date_of_birth", "place_of_birth", "gender", "marital_status", "address", "pincode", "aadhaar_number", "mobile_number"],
    "income_certificate": ["name", "father_name", "date_of_birth", "gender", "address", "pincode", "occupation", "annual_income", "aadhaar_number", "mobile_number"],
    "caste_certificate": ["name", "father_name", "date_of_birth", "gender", "caste_category", "caste_name", "address", "pincode", "aadhaar_number", "mobile_number"],
    "birth_certificate": ["child_name", "date_of_birth", "gender", "place_of_birth", "father_name", "mother_name", "address", "pincode", "mobile_number"],
    "death_certificate": ["deceased_name", "gender", "date_of_death", "age_at_death", "place_of_death", "father_name", "address", "pincode", "mobile_number"],
    "domicile_certificate": ["name", "father_name", "date_of_birth", "gender", "address", "pincode", "years_of_residence", "aadhaar_number", "mobile_number"],
    "ration_card": ["head_name", "father_name", "date_of_birth", "gender", "address", "pincode", "family_members", "annual_income", "aadhaar_number", "mobile_number"],
    "driving_license": ["name", "father_name", "date_of_birth", "gender", "license_class", "address", "pincode", "aadhaar_number", "mobile_number"],
    "learner_licence": ["name", "father_name", "date_of_birth", "gender", "license_class", "qualification", "address", "pincode", "aadhaar_number", "mobile_number"],
    "pension_scheme": ["name", "father_name", "date_of_birth", "gender", "pension_type", "address", "aadhaar_number", "bank_account_number", "mobile_number"],
    "disability_certificate": ["name", "father_name", "date_of_birth", "gender", "disability_type", "disability_percent", "address", "aadhaar_number", "mobile_number"],
    "marriage_certificate": ["husband_name", "wife_name", "date_of_marriage", "place_of_marriage", "address", "pincode", "mobile_number"],
    "scholarship": ["name", "father_name", "mother_name", "date_of_birth", "gender", "caste_category", "annual_income", "institution_name", "course_name", "class_studying", "marks_percent", "bank_name", "bank_account_number", "aadhaar_number", "mobile_number"],
    "ayushman_card": ["name", "father_name", "date_of_birth", "gender", "ration_card_number", "family_members", "address", "district", "pincode", "aadhaar_number", "mobile_number"],
    "ews_certificate": ["name", "father_name", "date_of_birth", "gender", "address", "district", "pincode", "occupation", "annual_income", "family_members", "aadhaar_number", "mobile_number"],
    "obc_certificate": ["name", "father_name", "date_of_birth", "gender", "caste_name", "annual_income", "address", "district", "pincode", "aadhaar_number", "mobile_number"],
    "e_shram_registration": ["name", "father_name", "date_of_birth", "gender", "occupation", "qualification", "address", "district", "pincode", "aadhaar_number", "mobile_number", "bank_account_number", "ifsc_code"],
}


def _submission_value_is_valid(field, value):
    """Re-check restricted values at the API boundary, not only in the browser flow."""
    if not isinstance(value, str):
        return False
    value = value.strip()
    if not value:
        return False
    spec = FIELD_SPECS.get(field)
    if not spec:
        # Unrestricted text fields still must be non-empty strings.
        return True
    kind = spec["type"]
    if kind == "name":
        return bool(value) and all(ch.isalpha() or ch.isspace() or ch in ".'’-" for ch in value)
    if kind == "digits":
        return value.isdigit() and len(value) in spec["lens"] and (not spec.get("first") or value[0] in spec["first"])
    if kind == "identity_code":
        pattern = spec.get("pattern", "")
        return bool(re.fullmatch(pattern, value.upper()))
    if kind == "date":
        try:
            datetime.strptime(value, "%d/%m/%Y")
            return datetime.strptime(value, "%d/%m/%Y").date() <= datetime.now().date()
        except ValueError:
            return False
    if kind == "amount":
        digits = value.replace(",", "")
        return digits.isdigit() and int(digits) > 0
    if kind == "count":
        return value.isdigit() and spec["min"] <= int(value) <= spec["max"]
    if kind == "choice":
        return match_choice(field, value) is not None
    if kind in ("address", "text"):
        return True
    return False


@app.post("/submit-form")
def submit_form(
    form_id: str = Form(...),
    form_name: str = Form(...),
    fields: str = Form("{}"),
    confirmed: str = Form("false"),
):
    import json
    if form_id not in IMPORTANT_FORM_IDS or form_id not in FORM_DISPLAY_NAMES:
        return {"success": False, "error": "Unsupported form."}
    if form_name.strip() != FORM_DISPLAY_NAMES[form_id]:
        return {"success": False, "error": "Form ID and form name do not match."}
    if confirmed.strip().lower() != "true":
        return {"success": False, "error": "Final confirmation is required."}
    try:
        data = json.loads(fields)
    except (TypeError, ValueError):
        return {"success": False, "error": "Form data must be valid JSON."}
    if not isinstance(data, dict):
        return {"success": False, "error": "Form data must be an object."}

    if form_id == "aadhaar_update":
        allowed_update_fields = {"name", "address", "date_of_birth", "mobile_number"}
        keys = set(data)
        if "aadhaar_number" not in keys or len(keys) != 2 or len(keys & allowed_update_fields) != 1:
            return {"success": False, "error": "Aadhaar Update requires the Aadhaar number and exactly one selected update field."}
        required = list(data)
    else:
        required = FORM_REQUIRED_FIELDS.get(form_id)
        if not required:
            return {"success": False, "error": "Required-field rules are not configured for this form."}
        if set(data) != set(required):
            missing = [k for k in required if k not in data or str(data.get(k, "")).strip() == ""]
            extra = sorted(set(data) - set(required))
            return {"success": False, "error": "Required fields are missing or unexpected fields were supplied.",
                    "missing_fields": missing, "unexpected_fields": extra}

    invalid = [key for key in required if not _submission_value_is_valid(key, data.get(key, ""))]
    if invalid:
        return {"success": False, "error": "One or more fields failed validation.", "invalid_fields": invalid}

    reference_id = "AWZ-" + "".join(secrets.choice("0123456789") for _ in range(8))
    return {"success": True, "reference_id": reference_id,
            "message": f"{form_name} submitted successfully.", "submitted_data": data}


# ---------------------------------------------------------------------
# FORM SELECTION BY VOICE
# ---------------------------------------------------------------------
# ---------------------------------------------------------------------
# FORM CATALOG (generated from catalog.py — 41 government forms)
# ---------------------------------------------------------------------
FORM_KEYWORDS = {
    "voter_correction": ["voter id correction", "voter card correction", "correction in voter", "voter correction", "voter id change", "voter card change"],
    "pan_correction": ["pan correction", "pan card correction", "correction in pan", "pan card change", "pan change", "pan update"],
    "learner_licence": ["learner licence", "learner license", "learners licence", "learners license", "learning licence", "learning license", "ll licence"],
    "vehicle_registration": ["vehicle registration", "registration certificate", "rc book", "bike registration", "car registration", "vehicle rc"],
    "aadhaar_update": ["aadhaar update", "aadhar update", "adhar update", "update aadhaar", "update aadhar"],
    "income_certificate": ["income certificate", "income cert"],
    "caste_certificate": ["caste certificate", "caste cert"],
    "birth_certificate": ["birth certificate", "birth cert"],
    "death_certificate": ["death certificate", "death cert"],
    "domicile_certificate": ["domicile certificate", "residence certificate", "residence proof", "residency certificate", "native certificate"],
    "ration_card": ["ration card"],
    "pan_card": ["pan card"],
    "voter_id": ["voter id", "voter card", "voter registration"],
    "driving_license": ["driving license", "driving licence"],
    "passport": ["passport"],
    "pension_scheme": ["pension"],
    "disability_certificate": ["disability certificate", "disabled certificate", "handicap certificate", "pwd certificate"],
    "marriage_certificate": ["marriage certificate", "marriage registration"],
    "employment_registration": ["employment registration", "unemployment registration", "employment exchange"],
    "ews_certificate": ["ews certificate", "ews", "economically weaker", "economically weaker section"],
    "obc_certificate": ["obc certificate", "non creamy layer", "non-creamy layer", "obc ncl", "backward class certificate", "bc certificate"],
    "e_shram_registration": ["e-shram", "e shram", "eshram", "e-shram card", "shram card"],
    "scholarship": ["scholarship", "scholar ship", "fee reimbursement"],
    "ayushman_card": ["ayushman", "pm jay", "pmjay", "health card", "ayushman bharat"],
    "aarogyasri_card": ["aarogyasri", "arogyasri", "aarogya sri", "arogya sri"],
    "pm_kisan": ["pm kisan", "kisan samman", "pm-kisan", "farmer registration", "kisan registration", "kisan yojana"],
    "rythu_bandhu": ["rythu bandhu", "raithu bandhu", "rythu bharosa", "raithu bharosa", "rythu", "raithu", "farmer investment support"],
    "mgnrega_job_card": ["mgnrega", "nrega", "job card", "narega", "rural employment guarantee", "employment guarantee"],
    "jan_dhan": ["jan dhan", "jandhan", "pmjdy", "zero balance account", "bank account opening", "open bank account", "bank account"],
    "ujjwala_lpg": ["ujjwala", "lpg", "gas connection", "gas cylinder", "cooking gas", "new gas"],
    "senior_citizen_card": ["senior citizen", "senior card", "old age card", "elderly card"],
    "electricity_connection": ["electricity", "electric connection", "power connection", "current connection", "new meter", "light connection"],
    "water_connection": ["water connection", "tap connection", "drinking water", "nal connection", "water tap"],
    "udyam_registration": ["udyam", "msme", "udyog aadhaar", "small business registration", "enterprise registration"],
    "trade_license": ["trade licence", "trade license", "shop licence", "shop license", "business licence", "business license", "shop registration"],
    "rti_application": ["rti", "right to information", "information act"],
    "land_records": ["land record", "pahani", "land records", "patta", "pattadar", "khatauni", "land copy", "adangal"],
    "labour_card": ["labour card", "labor card", "labour registration", "labor registration", "construction worker", "worker registration", "shramik"],
    "crop_insurance": ["crop insurance", "fasal bima", "pmfby", "crop bima", "pantala bima"],
    "sukanya_samriddhi": ["sukanya", "sukanya samriddhi", "girl child account"],
}
FORM_DISPLAY_NAMES = {
    "voter_correction": "Voter ID Correction",
    "pan_correction": "PAN Correction",
    "learner_licence": "Learner's Licence",
    "vehicle_registration": "Vehicle Registration (RC)",
    "aadhaar_update": "Aadhaar Update",
    "income_certificate": "Income Certificate",
    "caste_certificate": "Caste Certificate",
    "birth_certificate": "Birth Certificate",
    "death_certificate": "Death Certificate",
    "domicile_certificate": "Domicile / Residence Certificate",
    "ration_card": "Ration Card",
    "pan_card": "PAN Card",
    "voter_id": "Voter ID Card",
    "driving_license": "Driving License",
    "passport": "Passport",
    "pension_scheme": "Pension Scheme",
    "disability_certificate": "Disability Certificate",
    "marriage_certificate": "Marriage Certificate",
    "employment_registration": "Employment Registration",
    "ews_certificate": "EWS Certificate",
    "obc_certificate": "OBC (Non-Creamy Layer) Certificate",
    "e_shram_registration": "e-Shram Card Registration",
    "scholarship": "Scholarship Application",
    "ayushman_card": "Ayushman Bharat (PM-JAY) Health Card",
    "aarogyasri_card": "Aarogyasri Health Card",
    "pm_kisan": "PM-KISAN Farmer Registration",
    "rythu_bandhu": "Rythu Bandhu / Farmer Investment Support",
    "mgnrega_job_card": "MGNREGA Job Card",
    "jan_dhan": "Jan Dhan Bank Account (PMJDY)",
    "ujjwala_lpg": "LPG Connection (Ujjwala)",
    "senior_citizen_card": "Senior Citizen Card",
    "electricity_connection": "New Electricity Connection",
    "water_connection": "New Water Connection",
    "udyam_registration": "Udyam (MSME) Registration",
    "trade_license": "Trade Licence",
    "rti_application": "RTI Application",
    "land_records": "Land Record / Pahani Copy",
    "labour_card": "Labour / Construction Worker Registration",
    "crop_insurance": "Crop Insurance (PMFBY)",
    "sukanya_samriddhi": "Sukanya Samriddhi Account",
}
FORM_WORD_PAIRS = {
    "aadhaar_update": (["aadhaar", "aadhar", "adhar", "adhaar"], ["update", "aptet", "apdate", "correction", "change"]),
    "income_certificate": (["income"], ["certificate", "cert"]),
    "caste_certificate": (["caste"], ["certificate", "cert"]),
    "birth_certificate": (["birth"], ["certificate", "cert"]),
    "death_certificate": (["death"], ["certificate", "cert"]),
    "ration_card": (["ration"], ["card"]),
    "pan_card": (["pan"], ["card"]),
    "voter_id": (["voter"], ["id", "card"]),
    "driving_license": (["driving"], ["license", "licence"]),
}
# last resort: one distinctive word is enough
FORM_SINGLE_WORDS = {
    "learner": "learner_licence",
    "learners": "learner_licence",
    "learning": "learner_licence",
    "rc": "vehicle_registration",
    "aadhaar": "aadhaar_update",
    "aadhar": "aadhaar_update",
    "adhar": "aadhaar_update",
    "adhaar": "aadhaar_update",
    "income": "income_certificate",
    "caste": "caste_certificate",
    "domicile": "domicile_certificate",
    "ration": "ration_card",
    "voter": "voter_id",
    "driving": "driving_license",
    "pension": "pension_scheme",
    "disability": "disability_certificate",
    "marriage": "marriage_certificate",
    "employment": "employment_registration",
    "ews": "ews_certificate",
    "obc": "obc_certificate",
    "eshram": "e_shram_registration",
    "shram": "e_shram_registration",
    "scholarship": "scholarship",
    "ayushman": "ayushman_card",
    "aarogyasri": "aarogyasri_card",
    "arogyasri": "aarogyasri_card",
    "kisan": "pm_kisan",
    "rythu": "rythu_bandhu",
    "raithu": "rythu_bandhu",
    "mgnrega": "mgnrega_job_card",
    "nrega": "mgnrega_job_card",
    "narega": "mgnrega_job_card",
    "jandhan": "jan_dhan",
    "pmjdy": "jan_dhan",
    "ujjwala": "ujjwala_lpg",
    "lpg": "ujjwala_lpg",
    "senior": "senior_citizen_card",
    "electricity": "electricity_connection",
    "udyam": "udyam_registration",
    "msme": "udyam_registration",
    "trade": "trade_license",
    "rti": "rti_application",
    "pahani": "land_records",
    "patta": "land_records",
    "khatauni": "land_records",
    "labour": "labour_card",
    "labor": "labour_card",
    "shramik": "labour_card",
    "pmfby": "crop_insurance",
    "sukanya": "sukanya_samriddhi",
}
# Keep the voice selector and frontend catalogue in sync: only these 21 core services are enabled.
IMPORTANT_FORM_IDS = {'aadhaar_update', 'pan_card', 'pan_correction', 'voter_id', 'voter_correction', 'passport', 'income_certificate', 'caste_certificate', 'birth_certificate', 'death_certificate', 'domicile_certificate', 'ration_card', 'driving_license', 'learner_licence', 'pension_scheme', 'disability_certificate', 'marriage_certificate', 'scholarship', 'ayushman_card', 'ews_certificate', 'obc_certificate', 'e_shram_registration'}
FORM_KEYWORDS = {k: v for k, v in FORM_KEYWORDS.items() if k in IMPORTANT_FORM_IDS}
FORM_DISPLAY_NAMES = {k: v for k, v in FORM_DISPLAY_NAMES.items() if k in IMPORTANT_FORM_IDS}
FORM_WORD_PAIRS = {k: v for k, v in FORM_WORD_PAIRS.items() if k in IMPORTANT_FORM_IDS}
FORM_SINGLE_WORDS = {k: v for k, v in FORM_SINGLE_WORDS.items() if v in IMPORTANT_FORM_IDS}

FORM_NATIVE = [
    ("voter_correction", ["ఓటర్+సవరణ", "ఓటరు+సవరణ", "ఓటర్+మార్పు", "वोटर+सुधार", "वोटर+बदल", "मतदाता+सुधार"]),
    ("pan_correction", ["పాన్+సవరణ", "పాన్+మార్పు", "పాన్+అప్డేట్", "पैन+सुधार", "पैन+बदल", "पैन+अपडेट"]),
    ("learner_licence", ["లెర్నర్", "లెర్నింగ్", "लर्नर", "लर्निंग"]),
    ("vehicle_registration", ["వాహన+రిజిస్ట్రేషన్", "వాహనరిజిస్ట్రేషన్", "ఆర్సీ", "वाहन+पंजीकरण", "वाहन+रजिस्ट्रेशन", "आरसी"]),
    ("aadhaar_update", ["ఆధార్", "आधार"]),
    ("income_certificate", ["ఆదాయ", "ఇన్కమ్", "आयप्रमाण", "आयका", "इनकम"]),
    ("caste_certificate", ["కుల", "కాస్ట్", "जाति", "कास्ट"]),
    ("birth_certificate", ["జనన", "जन्मप्रमाण", "जन्म"]),
    ("death_certificate", ["మరణ", "मृत्यु"]),
    ("domicile_certificate", ["నివాస", "निवास", "डोमिसाइल", "డొమిసైల్"]),
    ("ration_card", ["రేషన్", "राशन"]),
    ("pan_card", ["పాన్", "पैन"]),
    ("voter_id", ["ఓటర్", "ఓటరు", "వోటర్", "वोटर", "मतदाता"]),
    ("driving_license", ["డ్రైవింగ్", "ड्राइविंग", "ड्राईविंग"]),
    ("passport", ["పాస్పోర్ట", "పాస్పోర్ట్", "पासपोर्ट"]),
    ("pension_scheme", ["పింఛన", "పెన్షన్", "पेंशन"]),
    ("disability_certificate", ["వికలాంగ", "దివ్యాంగ", "दिव्यांग", "विकलांग"]),
    ("marriage_certificate", ["వివాహ", "పెళ్లి", "పెళ్ళి", "विवाह", "शादी"]),
    ("employment_registration", ["ఉపాధికల్పన", "నిరుద్యోగ", "ఎంప్లాయ్మెంట్", "रोजगार", "एम्प्लॉयमेंट"]),
    ("ews_certificate", ["ఈడబ్ల్యూఎస్", "ఈడబ్ల్యుఎస్", "ईडब्ल्यूएस", "ईडब्लूएस"]),
    ("obc_certificate", ["ఓబీసీ", "బీసీసర్టిఫికేట్", "ओबीसी"]),
    ("e_shram_registration", ["ఈశ్రమ్", "ఈ-శ్రమ్", "ईश्रम", "ई-श्रम"]),
    ("scholarship", ["స్కాలర్షిప్", "స్కాలర్", "ఉపకారవేతన", "छात्रवृत्ति", "स्कॉलरशिप"]),
    ("ayushman_card", ["ఆయుష్మాన్", "आयुष्मान"]),
    ("aarogyasri_card", ["ఆరోగ్యశ్రీ", "ఆరోగ్య", "आरोग्यश्री"]),
    ("pm_kisan", ["కిసాన్", "రైతుసమ్మాన్", "किसान", "किसानसम्मान"]),
    ("rythu_bandhu", ["రైతుబంధు", "రైతుభరోసా", "రైతు", "रायथु", "रैतु"]),
    ("mgnrega_job_card", ["ఉపాధిహామీ", "జాబ్కార్డ్", "జాబ్కార్డు", "నరేగా", "मनरेगा", "जॉबकार्ड", "नरेगा"]),
    ("jan_dhan", ["జన్ధన్", "జనధన్", "బ్యాంకుఖాతా", "जनधन", "बैंकखाता"]),
    ("ujjwala_lpg", ["ఉజ్వల", "గ్యాస్", "ఎల్పీజీ", "उज्ज्वला", "उज्जवला", "गैस", "एलपीजी"]),
    ("senior_citizen_card", ["సీనియర్", "వయోవృద్ధ", "वरिष्ठ", "सीनियर"]),
    ("electricity_connection", ["విద్యుత్", "కరెంట్", "బిజిలీ", "बिजली", "करंट"]),
    ("water_connection", ["నీటి+కనెక్షన్", "నల్లా", "తాగునీరు", "पानी+कनेक्शन", "नल+कनेक्शन", "नलकनेक्शन"]),
    ("udyam_registration", ["ఉద్యమ్", "ఎంఎస్ఎంఈ", "उद्यम", "एमएसएमई"]),
    ("trade_license", ["ట్రేడ్", "వ్యాపారలైసెన్స్", "ट्रेड", "व्यापार"]),
    ("rti_application", ["సమాచారహక్కు", "ఆర్టీఐ", "सूचनाकाअधिकार", "आरटीआई", "सूचनाअधिकार"]),
    ("land_records", ["పహాణీ", "పహాణి", "భూరికార్డు", "భూమి", "పట్టా", "जमीन", "भूमि", "खतौनी"]),
    ("labour_card", ["లేబర్", "కార్మిక", "श्रमिक", "लेबर", "मजदूर", "मज़दूर"]),
    ("crop_insurance", ["పంటబీమా", "ఫసల్", "फसलबीमा", "फसल"]),
    ("sukanya_samriddhi", ["సుకన్య", "सुकन्या"]),
]
FORM_NATIVE = [(fid, words) for fid, words in FORM_NATIVE if fid in IMPORTANT_FORM_IDS]



def _kw_hit(k, t):
    """Whole-word match (short words like 'rti', 'ews', 'rc' must never match inside other words)."""
    pat = r"\b" + re.escape(k) + (r"\b" if len(k) <= 4 else "")
    return re.search(pat, t) is not None


def _nflat(x):
    x = unicodedata.normalize("NFC", (x or "").lower())
    return re.sub(r"[\s\u200b-\u200d\u2060\ufeff.,;:!?\-\"'()]+", "", x)


def detect_form_native(raw):
    """Match the Telugu / Hindi words directly on the ORIGINAL speech ("a+b" = both words must be present)."""
    n = _nflat(raw)
    if not n:
        return None
    for form_id, aliases in FORM_NATIVE:
        for a in aliases:
            parts = [_nflat(p) for p in a.split("+")]
            if all(p and p in n for p in parts):
                return form_id
    return None


def detect_form(text_en, raw=None):
    t = (text_en or "").lower()
    for form_id, kws in FORM_KEYWORDS.items():
        if any(_kw_hit(k, t) for k in kws):
            return form_id
    for form_id, (a, bb) in FORM_WORD_PAIRS.items():
        if any(re.search(r"\b" + w, t) for w in a) and any(w in t for w in bb):
            return form_id
    for word, form_id in FORM_SINGLE_WORDS.items():
        if _kw_hit(word, t):
            return form_id
    if raw:
        return detect_form_native(raw)
    return None


@app.get("/forms")
def list_forms():
    """How many forms AawaazSeva supports, and which."""
    return {"count": len(FORM_DISPLAY_NAMES),
            "forms": [{"id": k, "name": v} for k, v in FORM_DISPLAY_NAMES.items()]}


@app.post("/select-form")
def select_form(audio: UploadFile = File(...), language: str = Form("te")):
    data = audio.file.read()
    stt = run_asr(data, language)
    if not stt.get("success"):
        return {"success": False, "stage": "speech-to-text", "details": stt}
    raw = stt["text"]
    en = translate_to_english(raw, language)
    if is_exit_command(raw, en):
        return {"success": True, "exit": True, "recognized_text": raw, "text_en": en, "form_id": None}
    form_id = detect_form(en, raw)
    if not form_id and language != "en":  # maybe they said the form name in English
        stt_en = run_asr(data, "en")
        raw_e = (stt_en.get("text") or "").strip() if stt_en.get("success") else ""
        if raw_e:
            if is_exit_command(raw_e, raw_e):
                return {"success": True, "exit": True, "recognized_text": raw_e, "text_en": raw_e, "form_id": None}
            fid = detect_form(raw_e)
            if fid:
                form_id, raw, en = fid, raw_e, raw_e
    out = {"success": True, "recognized_text": raw, "text_en": en, "form_id": form_id}
    if form_id:
        out["form_name"] = FORM_DISPLAY_NAMES[form_id]
    return out
