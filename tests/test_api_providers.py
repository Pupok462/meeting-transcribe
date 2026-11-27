"""Provider contract and privacy tests using mocked HTTP and synthetic WAV only."""
import argparse
import io
import importlib.util
import sys
import json
import os
import shutil
import tempfile
import unittest
import urllib.error
import wave
from pathlib import Path
from unittest.mock import patch

import api_providers as ap
import portable

KEY="synthetic-test-key-123"


def wav(path,seconds=1):
    with wave.open(str(path),"wb") as w:
        w.setnchannels(1);w.setsampwidth(2);w.setframerate(16000)
        w.writeframes(b"\0\0"*16000*seconds)


def profile(adapter="openai-stt",fmt="verbose_json",name="test",chunk=5):
    endpoint="https://example.invalid/v1/endpoint"
    if adapter=="gemini-chat":
        endpoint="https://example.invalid/models/{model}:generateContent"
    return ap.Profile(name,adapter,endpoint,"test-model",key_env="TEST_PROVIDER_KEY",response_format=fmt,chunk_seconds=chunk)


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.config=self.root/"providers.json"
        self.env=patch.dict(os.environ,{"TEST_PROVIDER_KEY":KEY});self.env.start()
        self.config_patch=patch.object(ap,"config_path",return_value=self.config);self.config_patch.start()
        self.recording=self.root/"secret-named-audio.wav";wav(self.recording)

    def tearDown(self):
        self.config_patch.stop();self.env.stop();self.temp.cleanup()

    def test_profile_storage_never_serializes_key_and_no_network(self):
        with patch.object(ap,"request_json") as send,patch("builtins.print") as printed:
            status=ap.main(["add","custom","--adapter","openai-stt","--endpoint","https://example.invalid/v1/transcribe","--model","foo","--key-env","TEST_PROVIDER_KEY"])
            self.assertEqual(status,0)
            self.assertEqual(ap.main(["list"]),0)
            send.assert_not_called()
            self.assertNotIn(KEY,str(printed.call_args_list))
        self.assertNotIn(KEY,self.config.read_text())
        loaded=ap.profile("custom","stt")
        self.assertEqual(loaded.key_env,"TEST_PROVIDER_KEY")
        self.assertEqual(ap.resolve_key(loaded),KEY)

    def test_invalid_endpoints_and_auth(self):
        for url in ("http://example.invalid/transcribe","https://user:secret@example.invalid/x","https://example.invalid/x?key=secret","https://example.invalid/x#fragment","file:///tmp/a"):
            with self.subTest(url=url),self.assertRaises(ap.ProviderError):
                ap.Profile("p","openai-stt",url,"m",key_env="TEST_PROVIDER_KEY").validate()
        ap.Profile("local","openai-chat","http://127.0.0.1:11434/v1/chat/completions","x",auth="none").validate()
        with self.assertRaises(ap.ProviderError):
            ap.Profile("p","openai-stt","https://example.invalid/x","m",auth="header:Host",key_env="TEST_PROVIDER_KEY").validate()

    def test_precise_audio_and_text_authorization(self):
        ap.save_profiles({"stt":profile(name="stt"),"notes":profile("openai-chat",name="notes")})
        with patch.object(ap,"request_json") as send:
            for args in (argparse.Namespace(stt_provider="stt",notes_provider=None,allow_audio_upload=False,allow_transcript_upload=False),
                         argparse.Namespace(stt_provider=None,notes_provider="notes",allow_audio_upload=False,allow_transcript_upload=False)):
                with self.assertRaises(ap.ProviderError):
                    ap.selected(args)
            with self.assertRaises(ap.ProviderError):ap.APISTT(profile())
            with self.assertRaises(ap.ProviderError):ap.chat(profile("openai-chat"),"s","private")
            send.assert_not_called()

    def test_stt_chunk_timestamps_and_privacy(self):
        wav(self.recording,11)
        p=profile()
        with patch.object(ap,"request_json",return_value={"segments":[{"start":0.25,"end":0.75,"text":"synthetic words"}],"language":"en"}) as send:
            e=ap.APISTT(p,authorized=True)
            result=e.transcribe(self.recording,"auto","PRIVATE_DICTIONARY")
            e.close()
        self.assertEqual([r["start"] for r in result["segments"]],[0.25,5.25,10.25])
        self.assertEqual(send.call_count,3)
        for call in send.call_args_list:
            url,body,headers,timeout=call.args
            self.assertEqual(url,p.endpoint);self.assertEqual(headers["Authorization"],"Bearer "+KEY)
            self.assertNotIn(b"PRIVATE_DICTIONARY",body)
            self.assertNotIn(self.recording.name.encode(),body)
            self.assertNotIn(b'name="language"',body)
            self.assertIn(b'filename="audio.wav"',body)

    def test_no_timestamps_remain_unknown(self):
        with patch.object(ap,"request_json",return_value={"text":"Untimed synthetic transcript"}):
            result=ap.APISTT(profile(fmt="json"),authorized=True).transcribe(self.recording,"en")
        self.assertIsNone(result["segments"][0]["start"])
        self.assertIsNone(result["segments"][0]["end"])
        self.assertEqual(result["text"],"Untimed synthetic transcript")

    def test_deepgram_utterance_contract(self):
        p=profile("deepgram-stt")
        p=ap.Profile(**{**ap.asdict(p),"auth":"token"})
        fixture={"results":{"channels":[{"alternatives":[{"transcript":"Synthetic speech"}]}],"utterances":[{"start":0.1,"end":0.9,"transcript":"Synthetic speech"}]}}
        with patch.object(ap,"request_json",return_value=fixture) as send:
            result=ap.APISTT(p,authorized=True).transcribe(self.recording,"en")
        self.assertEqual(result["segments"][0]["start"],0.1)
        url,body,headers,_=send.call_args.args
        self.assertIn("utterances=true",url);self.assertEqual(headers["Authorization"],"Token "+KEY)
        self.assertEqual(headers["Content-Type"],"audio/wav");self.assertTrue(body.startswith(b"RIFF"))

    def test_notes_adapters_and_key_headers(self):
        cases=[
            ("openai-chat","Authorization",{"choices":[{"message":{"content":"Summary"}}]}),
            ("anthropic-chat","x-api-key",{"content":[{"type":"text","text":"Summary"}]}),
            ("gemini-chat","x-goog-api-key",{"candidates":[{"content":{"parts":[{"text":"Summary"}]}}]})]
        for adapter,header,fixture in cases:
            p=profile(adapter)
            if header!="Authorization":
                p=ap.Profile(**{**ap.asdict(p),"auth":"header:"+header})
            with self.subTest(adapter=adapter),patch.object(ap,"request_json",return_value=fixture) as send:
                self.assertEqual(ap.chat(p,"System","synthetic context",authorized=True),"Summary")
                url,body,headers,_=send.call_args.args
                self.assertIn("synthetic context",body.decode())
                self.assertIn(KEY,headers[header])
                self.assertNotIn(KEY,url)
                self.assertNotIn(KEY,body.decode())
                if adapter=="gemini-chat":self.assertIn("models/test-model",url)
                if adapter=="anthropic-chat":self.assertEqual(headers["anthropic-version"],"2023-06-01")

    def test_http_error_redacted_and_redirect_denied(self):
        error=urllib.error.HTTPError("https://example.invalid/x",401,KEY,None,io.BytesIO(KEY.encode()))
        with patch.object(ap.urllib.request,"build_opener") as make:
            make.return_value.open.side_effect=error
            with self.assertRaises(ap.ProviderError) as e:
                ap.request_json("https://example.invalid/x",b"test",{"Authorization":"Bearer "+KEY},10)
            self.assertIn("401",str(e.exception));self.assertNotIn(KEY,str(e.exception))
        with self.assertRaises(ap.ProviderError):
            ap.NoRedirect().redirect_request(None,None,307,"Moved",{},"https://other.invalid")

    def test_invalid_provider_response_is_rejected(self):
        with patch.object(ap,"request_json",return_value={"segments":[{"start":0,"end":999,"text":"invalid"}]}):
            with self.assertRaises(ap.ProviderError):ap.APISTT(profile(),authorized=True).transcribe(self.recording,"en")
        with patch.object(ap,"request_json",return_value={"error":{"message":KEY}}):
            with self.assertRaises(ap.ProviderError) as e:ap.APISTT(profile(),authorized=True).transcribe(self.recording,"en")
            self.assertNotIn(KEY,str(e.exception))

    def test_portable_api_two_tracks_and_no_local_load(self):
        session=self.root/"session";session.mkdir()
        wav(session/"me.wav");wav(session/"them.wav")
        (session/"session.json").write_text(json.dumps({"offsets":{"them":3}}))
        with patch.object(ap,"request_json",side_effect=[{"segments":[{"start":0,"end":0.7,"text":"My decision"}]},
                    {"segments":[{"start":0.1,"end":0.8,"text":"Remote response"}]}]),patch.object(portable,"load_model") as local:
            out=portable.transcribe(session,None,session=True,stt_provider=profile(),allow_audio_upload=True)
            local.assert_not_called()
        self.assertIn("[00:03]",out.read_text())
        sidecar=json.loads((session/"meeting.segments.json").read_text())
        self.assertEqual(sidecar["tracks"][1]["segments"][0]["start_ms"],3100)
        self.assertIn("API test",sidecar["engine"])

    def test_portable_failure_does_not_publish_partial_result(self):
        session=self.root/"failed";session.mkdir();wav(session/"me.wav");wav(session/"them.wav")
        with patch.object(ap,"request_json",side_effect=[{"text":"partial"},ap.ProviderError("unavailable")]) as send:
            with self.assertRaises(ap.ProviderError):
                portable.transcribe(session,None,session=True,stt_provider=profile(),allow_audio_upload=True)
        self.assertEqual(send.call_count,2)
        self.assertFalse((session/"meeting.segments.json").exists());self.assertFalse(list(session.glob("*.transcript.md")))

    def test_portable_untimed_notes_preserved(self):
        stt=profile(fmt="json");notes=profile("openai-chat",name="notes")
        with patch.object(ap,"request_json",side_effect=[{"text":"Untimed synthetic speech"},{"choices":[{"message":{"content":"Summary"}}]}]) as send:
            out=portable.transcribe(self.recording,None,stt_provider=stt,notes_provider=notes,allow_audio_upload=True,allow_transcript_upload=True)
        self.assertIn("Untimed synthetic speech",out.read_text())
        self.assertIn("did not provide complete timestamps",out.read_text())
        self.assertNotIn("[00:00]",out.read_text())
        self.assertEqual(send.call_count,2)
        self.assertTrue(self.recording.with_name(self.recording.stem+".notes.md").exists())

    @unittest.skipUnless(importlib.util.find_spec("av"),"PyAV not installed")
    def test_portable_normalizes_stereo_pcm(self):
        source=self.root/"stereo.wav"
        with wave.open(str(source),"wb") as handle:
            handle.setnchannels(2);handle.setsampwidth(2);handle.setframerate(48000)
            handle.writeframes(b"\0\0\0\0"*48000)
        with portable.api_wav(source) as path:
            self.assertNotEqual(path,source)
            with wave.open(str(path),"rb") as normalized:
                self.assertEqual(normalized.getnchannels(),1)
                self.assertEqual(normalized.getframerate(),16000)
                self.assertEqual(normalized.getsampwidth(),2)
                self.assertAlmostEqual(normalized.getnframes()/16000,1,places=2)
        self.assertTrue(source.exists())

    @unittest.skipUnless(sys.platform=="darwin" and shutil.which("ffmpeg") and shutil.which("ffprobe"),"Native macOS FFmpeg test")
    def test_native_file_api_and_consent_gate(self):
        import transcribe
        ap.save_profiles({"test":profile()})
        common=["transcribe.py",str(self.recording),"--stt-provider","test","--no-diarize"]
        with patch("sys.argv",common),patch.object(ap,"request_json") as send:
            self.assertEqual(transcribe.main(),1);send.assert_not_called()
        with patch("sys.argv",common+["--allow-audio-upload"]),patch.object(ap,"request_json",return_value={"segments":[{"start":0,"end":0.8,"text":"Synthetic meeting"}]}),patch.object(transcribe,"WhisperServer") as local:
            self.assertEqual(transcribe.main(),0);local.assert_not_called()
        out=self.recording.with_name(self.recording.stem+".transcript.md")
        self.assertIn("API test",out.read_text());self.assertIn("Synthetic meeting",out.read_text())


if __name__=="__main__":
    unittest.main()
