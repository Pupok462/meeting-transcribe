import tempfile
import wave
from pathlib import Path
from portable import download_model, transcribe

def main():
    with tempfile.TemporaryDirectory() as d:
        root=Path(d)
        model=root/"tiny"
        download_model("tiny", model)
        audio=root/"synthetic.wav"
        with wave.open(str(audio),"wb") as w:
            w.setnchannels(1);w.setsampwidth(2);w.setframerate(16000)
            w.writeframes(b"\0\0"*32000)
        output=transcribe(audio,model,language="en")
        assert output.is_file()
        print("CPU Whisper backend loaded and processed synthetic input. No microphone captured.")
if __name__=="__main__": main()
