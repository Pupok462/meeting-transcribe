"""Optional provider adapters. No network by default; explicit per-run consent.

Profile metadata is non-secret. API credentials resolve from a named environment
variable, interactive prompt or optional OS keyring. No provider auto-discovery,
implicit fallback, redirects, callback URLs or secret-bearing log messages.
"""
from __future__ import annotations

import argparse
import getpass
import io
import json
import math
import os
import re
import secrets
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import wave
from dataclasses import asdict, dataclass
from pathlib import Path

from collab_sidecar import atomic_json

MAX_RESPONSE = 16 * 1024 * 1024
MAX_PROFILE_FILE = 256 * 1024
NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{0,63}")
ENV = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]{0,127}")
ADAPTERS = {"openai-stt":"stt", "deepgram-stt":"stt", "openai-chat":"notes",
            "anthropic-chat":"notes", "gemini-chat":"notes"}
# Presets pin the destination; custom profiles require an explicit URL and
# credential reference so a vendor's default key never follows a changed URL.
PRESETS = {
    "openai-stt": ("openai-stt","https://api.openai.com/v1/audio/transcriptions","OPENAI_API_KEY","bearer"),
    "polza-stt": ("openai-stt","https://polza.ai/api/v1/audio/transcriptions","POLZA_API_KEY","bearer"),
    "groq-stt": ("openai-stt","https://api.groq.com/openai/v1/audio/transcriptions","GROQ_API_KEY","bearer"),
    "deepgram-stt": ("deepgram-stt","https://api.deepgram.com/v1/listen","DEEPGRAM_API_KEY","token"),
    "openai-chat": ("openai-chat","https://api.openai.com/v1/chat/completions","OPENAI_API_KEY","bearer"),
    "polza-chat": ("openai-chat","https://polza.ai/api/v1/chat/completions","POLZA_API_KEY","bearer"),
    "groq-chat": ("openai-chat","https://api.groq.com/openai/v1/chat/completions","GROQ_API_KEY","bearer"),
    "openrouter-chat": ("openai-chat","https://openrouter.ai/api/v1/chat/completions","OPENROUTER_API_KEY","bearer"),
    "anthropic-chat": ("anthropic-chat","https://api.anthropic.com/v1/messages","ANTHROPIC_API_KEY","header:x-api-key"),
    "gemini-chat": ("gemini-chat","https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent","GEMINI_API_KEY","header:x-goog-api-key"),
}


class ProviderError(RuntimeError):
    pass


def require(value, message):
    if not value:
        raise ProviderError(message)


def config_path():
    if os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA", str(Path.home()/"AppData/Local")))/"MeetingTranscribe"
    else:
        root = Path.home()/".meeting-transcribe"
    return root/"providers.json"


def endpoint_url(url, adapter):
    require(isinstance(url,str) and len(url) <= 2048 and not any(ord(c)<33 for c in url),
            "Enter an explicit API endpoint URL without whitespace or credentials.")
    parsed = urllib.parse.urlsplit(url)
    require(parsed.hostname and not parsed.username and not parsed.password and not parsed.fragment,
            "Endpoint must not contain credentials or a URL fragment.")
    require(parsed.scheme == "https" or (parsed.scheme == "http" and parsed.hostname in ("localhost","127.0.0.1","::1")),
            "HTTPS is required for remote endpoints; HTTP is allowed only on loopback.")
    # Only non-secret API version query parameters are accepted. No callback,
    # token or API key in URL; adapters construct their own request parameters.
    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    require(all(k=="api-version" and re.fullmatch(r"[A-Za-z0-9.-]{1,40}",v) for k,v in query) and len(query)<=1,
            "Do not put keys or arbitrary parameters in the URL; only api-version is supported.")
    require(("{model}" in parsed.path) == (adapter=="gemini-chat"),
            "Gemini endpoints require {model} in the path; other adapters do not.")
    require("{" not in parsed.path.replace("{model}","") and "}" not in parsed.path.replace("{model}",""),
            "Invalid endpoint template.")
    return url


@dataclass(frozen=True)
class Profile:
    name: str
    adapter: str
    endpoint: str
    model: str
    auth: str = "bearer"
    key_env: str | None = None
    keyring: bool = False
    prompt_key: bool = False
    response_format: str = "verbose_json"
    chunk_seconds: int = 300
    timeout: int = 180
    max_tokens: int = 4096

    @property
    def capability(self):
        return ADAPTERS[self.adapter]

    def validate(self):
        require(isinstance(self.name,str) and NAME.fullmatch(self.name), "Invalid profile name.")
        require(self.adapter in ADAPTERS, "Unsupported adapter.")
        endpoint_url(self.endpoint,self.adapter)
        require(isinstance(self.model,str) and 0 < len(self.model) <= 200 and
                not any(ord(c)<32 or ord(c)==127 for c in self.model), "Invalid model identifier.")
        require(self.auth in ("bearer","token","none") or
                (isinstance(self.auth,str) and self.auth.startswith("header:") and
                 re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,63}",self.auth[7:]) and
                 self.auth[7:].lower() not in ("host","content-type","content-length","transfer-encoding","connection","cookie","proxy-authorization","anthropic-version")),
                "Unsupported credential header.")
        require(self.key_env is None or (isinstance(self.key_env,str) and ENV.fullmatch(self.key_env)), "Use a variable name, never a raw key.")
        require(type(self.keyring) is bool and type(self.prompt_key) is bool,"Invalid credential sources.")
        sources = int(bool(self.key_env))+int(self.keyring)+int(self.prompt_key)
        require(sources == (0 if self.auth=="none" else 1), "Choose exactly one credential source (or auth none).")
        require(self.response_format in ("verbose_json","json","diarized_json","text"),"Invalid STT response format.")
        require(type(self.chunk_seconds) is int and 5<=self.chunk_seconds<=600,"Chunk seconds must be 5–600.")
        require(type(self.timeout) is int and 5<=self.timeout<=1800,"Timeout must be 5–1800 seconds.")
        require(type(self.max_tokens) is int and 1<=self.max_tokens<=32768,"Invalid notes token limit.")
        return self


def load_profiles(path=None):
    path = Path(path or config_path())
    if not path.exists():
        return {}
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= MAX_PROFILE_FILE,"Invalid provider configuration.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        require(data.get("schema")==1 and isinstance(data["profiles"],list) and len(data["profiles"])<=100,"Unsupported profile file.")
        result = {}
        for row in data["profiles"]:
            p = Profile(**row).validate()
            require(p.name not in result,"Duplicate provider profile.")
            result[p.name]=p
        return result
    except (ValueError,TypeError,KeyError,AttributeError) as exc:
        raise ProviderError("Invalid provider configuration (not printed).") from None


def save_profiles(profiles,path=None):
    path=Path(path or config_path())
    require(not path.is_symlink(),"Configuration may not be a symbolic link.")
    require(len(profiles)<=100,"Maximum 100 profiles.")
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    atomic_json(path,{"schema":1,"profiles":[asdict(p.validate()) for p in sorted(profiles.values(),key=lambda p:p.name)]})
    if os.name!="nt":
        path.chmod(0o600)


def profile(name,capability,path=None):
    ps=load_profiles(path)
    require(name in ps,"Unknown provider profile. Run meeting-providers list.")
    result=ps[name]
    require(result.capability==capability,"Profile does not support this capability.")
    return result


def _vault():
    try:
        import keyring
        backend=keyring.get_keyring()
        # Fail closed for unknown/plaintext fallback backends.
        module=type(backend).__module__
        require(module in ("keyring.backends.macOS","keyring.backends.Windows",
                           "keyring.backends.SecretService","keyring.backends.kwallet"),
                "No supported OS credential vault. Use a named environment variable or interactive prompt.")
        return backend
    except ImportError:
        raise ProviderError("Optional keyring is not installed in this runtime. Use --key-env or --prompt-key.") from None


def vault_service(p):
    # Bind persistent secret to the exact destination and profile.
    import hashlib
    return "meeting-transcribe/"+p.name+"/"+hashlib.sha256(p.endpoint.encode()).hexdigest()


def resolve_key(p):
    if p.auth=="none":
        return None
    if p.key_env:
        key=os.environ.get(p.key_env)
    elif p.keyring:
        try:
            key=_vault().get_password(vault_service(p),"api-key")
        except ProviderError:
            raise
        except Exception:
            raise ProviderError("OS credential vault failed.") from None
    else:
        require(sys.stdin.isatty(),"Interactive key entry requires a terminal; use a secret environment variable instead.")
        key=getpass.getpass("API key (hidden): ")
    require(isinstance(key,str) and bool(key.strip()) and len(key)<=16384 and all(33<=ord(c)<=126 for c in key),
            "API credential is missing or invalid; configure its selected source.")
    return key


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward authentication or recording data to a new host.
        raise ProviderError("Provider redirected the request; verify and configure its final endpoint explicitly.")


def request_json(url, body, headers, timeout):
    # No proxy auto-discovery: data is sent only to the configured destination.
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
    try:
        req=urllib.request.Request(url,data=body,headers=dict(headers,Accept="application/json"),method="POST")
        with opener.open(req,timeout=timeout) as res:
            require("text/html" not in res.headers.get("Content-Type","").lower(),"Provider returned an HTML page, not an API result.")
            raw=res.read(MAX_RESPONSE+1)
            require(len(raw)<=MAX_RESPONSE,"Provider response exceeded the local size limit.")
            try:
                return json.loads(raw)
            except (ValueError,UnicodeDecodeError):
                try:
                    return raw.decode("utf-8")
                except UnicodeDecodeError:
                    raise ProviderError("Provider returned a non-text response.") from None
    except urllib.error.HTTPError as exc:
        # Never print response body, URL, request headers or provider error text.
        raise ProviderError(f"Provider HTTP {exc.code}; check credentials, model, quota and endpoint.") from None
    except (urllib.error.URLError,TimeoutError,OSError,ValueError,UnicodeError):
        raise ProviderError("Provider request failed or timed out; no automatic retry/fallback.") from None


def _headers(p,key):
    if p.auth=="none":
        return {}
    require(key is not None,"API credential is missing.")
    if p.auth in ("bearer","token"):
        return {"Authorization":("Bearer " if p.auth=="bearer" else "Token ")+key}
    return {p.auth[7:]:key}


def _multipart(fields,wav):
    boundary="mt-"+secrets.token_hex(24)
    parts=[]
    for name,value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.wav"\r\nContent-Type: audio/wav\r\n\r\n'.encode())
    parts.extend((wav,f"\r\n--{boundary}--\r\n".encode()))
    return b"".join(parts),f"multipart/form-data; boundary={boundary}"


def _chunks(path,seconds):
    """Bound HTTP bodies below common 25MB upload limits; exact chunk offsets."""
    with wave.open(str(path),"rb") as src:
        rate,channels,width=src.getframerate(),src.getnchannels(),src.getsampwidth()
        require(rate>0 and channels>0 and width>0 and src.getcomptype()=="NONE","Unsupported PCM WAV.")
        frames=max(1,min(rate*seconds,(20*1024*1024-4096)//(channels*width)))
        offset=0
        while True:
            raw=src.readframes(frames)
            if not raw:
                break
            require(len(raw)%(channels*width)==0,"Truncated PCM frame.")
            actual=len(raw)//(channels*width)
            buffer=io.BytesIO()
            with wave.open(buffer,"wb") as dst:
                dst.setnchannels(channels); dst.setsampwidth(width); dst.setframerate(rate); dst.writeframes(raw)
            yield buffer.getvalue(),offset/rate,actual/rate
            offset+=actual


def _normalize(data,duration):
    if isinstance(data,str):
        data={"text":data}
    require(isinstance(data,dict),"Unexpected STT response schema.")
    require("error" not in data,"Provider returned an error response.")
    require(isinstance(data.get("segments",[]),list),"Unexpected STT segments.")
    rows=[]
    for row in data.get("segments",[]):
        require(isinstance(row,dict) and isinstance(row.get("text"),str),"Invalid STT segment.")
        text=row["text"].strip()
        if not text:
            continue
        start,end=row.get("start"),row.get("end")
        if start is None or end is None:
            start=end=None
        else:
            require(type(start) in (int,float) and type(end) in (int,float) and math.isfinite(start) and math.isfinite(end)
                    and 0<=start<=end<=duration+1,"Out-of-range STT timestamps.")
            start,end=min(start,duration),min(end,duration)
        rows.append({"start":start,"end":end,"text":text})
    if not rows:
        require("text" in data or "segments" in data,"STT response contains no transcript field.")
        whole=data.get("text","")
        require(isinstance(whole,str),"Invalid STT transcript.")
        if whole.strip():
            rows.append({"start":None,"end":None,"text":whole.strip()})
    language=data.get("language")
    return rows,language if isinstance(language,str) else None


def _deepgram(data):
    try:
        results=data["results"]
        alternatives=results["channels"][0]["alternatives"]
        best=alternatives[0]
        text=best["transcript"]
        utterances=results.get("utterances") or []
        if not utterances and best.get("words"):
            # Preserve actual word times, not invented segment timestamps.
            utterances=[{"start":w["start"],"end":w["end"],"text":w.get("punctuated_word",w["word"])} for w in best["words"]]
        return {"text":text,"segments":[{"start":u["start"],"end":u["end"],"text":u.get("transcript",u.get("text",""))} for u in utterances],
                "language":results["channels"][0].get("detected_language")}
    except (KeyError,IndexError,TypeError,AttributeError):
        raise ProviderError("Unexpected Deepgram response schema.") from None


class APISTT:
    def __init__(self,p,*,authorized=False):
        require(authorized is True,"Explicit audio transfer authorization is required.")
        self.p=p.validate();require(p.capability=="stt","Not an STT profile.")
        self.key=resolve_key(p)

    def wait_ready(self):
        pass

    def close(self):
        self.key=None

    def transcribe(self,wav,language,prompt=""):
        p=self.p
        all_rows=[];language_detected=None;chunks=0
        try:
            for audio,offset,seconds in _chunks(wav,p.chunk_seconds):
                chunks+=1
                headers=_headers(p,self.key)
                if p.adapter=="openai-stt":
                    fields={"model":p.model,"response_format":p.response_format}
                    if language!="auto":
                        fields["language"]=language
                    # A custom dictionary may be confidential. Do not transmit it
                    # as prompt automatically even when audio upload is approved.
                    body,content_type=_multipart(fields,audio)
                    url=p.endpoint
                else:
                    query={"model":p.model,"smart_format":"true","utterances":"true"}
                    if language!="auto":
                        query["language"]=language
                    else:
                        query["detect_language"]="true"
                    url=p.endpoint+("&" if "?" in p.endpoint else "?")+urllib.parse.urlencode(query)
                    body,content_type=audio,"audio/wav"
                headers["Content-Type"]=content_type
                data=request_json(url,body,headers,p.timeout)
                if p.adapter=="deepgram-stt":
                    data=_deepgram(data)
                elif p.response_format!="text":
                    require(isinstance(data,dict),"Expected a JSON transcription response.")
                rows,lang=_normalize(data,seconds)
                language_detected=lang or language_detected
                for row in rows:
                    if row["start"] is not None:
                        row["start"]+=offset;row["end"]+=offset
                    all_rows.append(row)
        except (wave.Error,EOFError):
            raise ProviderError("API STT requires a PCM WAV; normalize the audio locally first.") from None
        require(chunks>0,"No audio samples to transcribe.")
        return {"segments":all_rows,"text":" ".join(r["text"] for r in all_rows),"language":language_detected or language}


def chat(p,system,user,*,authorized=False,key=None):
    require(authorized is True,"Explicit text transfer authorization is required.")
    p.validate();require(p.capability=="notes","Not a notes profile.")
    key=resolve_key(p) if key is None else key
    headers=_headers(p,key);headers["Content-Type"]="application/json";url=p.endpoint
    if p.adapter=="openai-chat":
        payload={"model":p.model,"messages":[{"role":"system","content":system},{"role":"user","content":user}]}
    elif p.adapter=="anthropic-chat":
        headers["anthropic-version"]="2023-06-01"
        payload={"model":p.model,"max_tokens":p.max_tokens,"system":system,"messages":[{"role":"user","content":user}]}
    else:
        url=url.replace("{model}",urllib.parse.quote(p.model,safe=""))
        payload={"system_instruction":{"parts":[{"text":system}]},"contents":[{"role":"user","parts":[{"text":user}]}],
                 "generationConfig":{"maxOutputTokens":p.max_tokens}}
    data=request_json(url,json.dumps(payload,ensure_ascii=False).encode("utf-8"),headers,p.timeout)
    try:
        if p.adapter=="openai-chat":
            text=data["choices"][0]["message"]["content"]
        elif p.adapter=="anthropic-chat":
            text="\n".join(b["text"] for b in data["content"] if b.get("type")=="text")
        else:
            text="\n".join(b["text"] for b in data["candidates"][0]["content"]["parts"] if "text" in b and not b.get("thought"))
        require(isinstance(text,str) and bool(text.strip()),"Provider produced no text.")
        return text
    except (KeyError,IndexError,TypeError,AttributeError):
        raise ProviderError("Unexpected or blocked notes response.") from None


def add_arguments(parser):
    parser.add_argument("--stt-provider",help="Named API STT profile; local ASR remains default.")
    parser.add_argument("--allow-audio-upload",action="store_true",help="Authorize the selected recording audio to that STT endpoint.")
    parser.add_argument("--notes-provider",help="Named API chat profile.")
    parser.add_argument("--allow-transcript-upload",action="store_true",help="Authorize transcript to that notes endpoint.")


def selected(args):
    require(bool(args.stt_provider)==bool(args.allow_audio_upload),"--stt-provider requires --allow-audio-upload (and vice versa).")
    require(bool(args.notes_provider)==bool(args.allow_transcript_upload),"--notes-provider requires --allow-transcript-upload (and vice versa).")
    return (profile(args.stt_provider,"stt") if args.stt_provider else None,
            profile(args.notes_provider,"notes") if args.notes_provider else None)


def public(p):
    return {**asdict(p),"capability":p.capability,"credential_source":("none" if p.auth=="none" else "os-vault" if p.keyring else "prompt" if p.prompt_key else "environment"),"environment_key_present":bool(os.environ.get(p.key_env or ""))}


def main(argv=None):
    os.umask(0o077)
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest="cmd",required=True)
    sub.add_parser("presets");sub.add_parser("list")
    q=sub.add_parser("add");q.add_argument("name")
    mode=q.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preset",choices=PRESETS);mode.add_argument("--adapter",choices=ADAPTERS)
    q.add_argument("--endpoint");q.add_argument("--model",required=True)
    q.add_argument("--auth");sources=q.add_mutually_exclusive_group()
    sources.add_argument("--key-env");sources.add_argument("--keyring",action="store_true");sources.add_argument("--prompt-key",action="store_true")
    q.add_argument("--response-format",choices=("verbose_json","json","diarized_json","text"),default="verbose_json")
    q.add_argument("--chunk-seconds",type=int,default=300);q.add_argument("--timeout",type=int,default=180)
    q.add_argument("--max-tokens",type=int,default=4096)
    for cmd in ("show","remove","key-set","test"):
        q=sub.add_parser(cmd);q.add_argument("name")
        if cmd=="test":
            q.add_argument("--allow-test-request",action="store_true",help="Send synthetic silence or a non-sensitive test prompt (may cost money).")
    args=parser.parse_args(argv)
    try:
        if args.cmd=="presets":
            print(json.dumps({k:{"adapter":a,"endpoint":u,"key_env":e,"auth":h} for k,(a,u,e,h) in PRESETS.items()},indent=2));return 0
        ps=load_profiles()
        if args.cmd=="list":
            print(json.dumps([public(p) for p in ps.values()],indent=2));return 0
        if args.cmd=="add":
            require(args.name not in ps,"Profile already exists; remove it or choose another name.")
            if args.preset:
                adapter,url,env,auth=PRESETS[args.preset]
                require(not args.endpoint,"Preset endpoints are pinned; use --adapter for a custom URL.")
            else:
                adapter,url,env,auth=args.adapter,args.endpoint,None,"bearer"
                require(url,"Custom adapters require --endpoint.")
            auth=args.auth or auth
            key_env=args.key_env if args.key_env else (env if not args.keyring and not args.prompt_key and auth!="none" else None)
            p=Profile(args.name,adapter,url,args.model,auth,key_env,args.keyring,args.prompt_key,
                      args.response_format,args.chunk_seconds,args.timeout,args.max_tokens).validate()
            ps[p.name]=p; save_profiles(ps); print(json.dumps(public(p),indent=2));return 0
        require(args.name in ps,"Unknown profile.")
        p=ps[args.name]
        if args.cmd=="show":
            print(json.dumps(public(p),indent=2))
        elif args.cmd=="remove":
            del ps[p.name];save_profiles(ps);print("Profile removed; external credential source unchanged.")
        elif args.cmd=="key-set":
            require(p.keyring and sys.stdin.isatty(),"Key entry requires an OS-keyring profile and interactive terminal.")
            key=getpass.getpass("API key (hidden): ")
            require(bool(key.strip()) and all(33<=ord(c)<=126 for c in key),"Invalid credential.")
            try:
                _vault().set_password(vault_service(p),"api-key",key)
            except ProviderError:
                raise
            except Exception:
                raise ProviderError("OS credential vault failed.") from None
            print("Credential saved in OS vault.")
        else:
            require(args.allow_test_request,"Test sends synthetic data and may incur cost; pass --allow-test-request explicitly.")
            if p.capability=="stt":
                with tempfile.TemporaryDirectory() as d:
                    path=Path(d)/"synthetic.wav"
                    with wave.open(str(path),"wb") as wav:
                        wav.setnchannels(1);wav.setsampwidth(2);wav.setframerate(16000);wav.writeframes(b"\0\0"*16000)
                    engine=APISTT(p,authorized=True)
                    try:engine.transcribe(path,"en")
                    finally:engine.close()
            else:
                chat(p,"Reply briefly.","Synthetic connection test. Reply OK.",authorized=True)
            print("Synthetic API request succeeded. No real recording or transcript was sent.")
        return 0
    except (ProviderError,OSError,ValueError) as exc:
        print(f"Provider operation failed: {exc if isinstance(exc,ProviderError) else 'Invalid configuration or local file operation.'}",file=sys.stderr)
        return 1


if __name__=="__main__":
    sys.exit(main())
