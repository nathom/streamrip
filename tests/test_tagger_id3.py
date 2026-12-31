from mutagen.id3 import APIC, ID3, TDRC

from streamrip.metadata.tagger import Container


def test_mp3_tags_are_written_as_id3v23(tmp_path):
    path = str(tmp_path / "a.mp3")
    audio = ID3()
    audio.add(TDRC(encoding=3, text="1998-02-13"))
    audio.add(APIC(encoding=3, mime="image/jpeg", type=3, data=b"jpg"))

    Container.MP3.save_audio(audio, path)

    saved = ID3(path, translate=False)
    assert saved.version == (2, 3, 0)
    assert str(saved["TYER"]) == "1998" and str(saved["TDAT"]) == "1302"
    assert saved.getall("APIC")[0].data == b"jpg"
