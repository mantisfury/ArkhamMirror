"""Create a tiny model without downloads, then read it in a fresh container."""

import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile

CACHE = "/app/embedding_cache"
NAME = "offline-test/tiny-bert"


def prepare():
    import torch
    from sentence_transformers import SentenceTransformer
    from transformers import BertConfig, BertModel, BertTokenizer

    torch.manual_seed(7)
    vocab = {word: i for i, word in enumerate(
        ["[PAD]", "[UNK]", "[CLS]", "[SEP]", "[MASK]", "closed", "case", "open"]
    )}
    config = BertConfig(vocab_size=len(vocab), hidden_size=16, intermediate_size=32,
                        num_hidden_layers=1, num_attention_heads=2)
    cache = Path(CACHE) / ("models--" + NAME.replace("/", "--"))
    revision = "1" * 40
    snapshot = cache / "snapshots" / revision
    with tempfile.TemporaryDirectory() as encoder:
        BertTokenizer(vocab=vocab).save_pretrained(encoder)
        BertModel(config).save_pretrained(encoder, safe_serialization=True)
        model = SentenceTransformer(encoder, device="cpu", local_files_only=True)
        model.save_pretrained(str(snapshot), safe_serialization=True)
    (cache / "refs").mkdir()
    (cache / "refs/main").write_text(revision, encoding="ascii")


def verify():
    from arkham_frame.services.models import ModelService
    from arkham_shard_embed.embedder import EmbedConfig, EmbeddingManager

    assert not os.access(CACHE, os.W_OK)
    service = ModelService(offline_mode=True, cache_path=os.environ["ARKHAM_MODEL_CACHE"])
    assert service._check_hf_model_installed(NAME)[0]
    manager = EmbeddingManager(EmbedConfig(model=NAME, device="cpu"))
    a = manager.embed_text("open case")
    b = manager.embed_text("closed case")
    assert len(a) == len(b) == 16
    assert all(math.isfinite(x) for x in a + b)
    assert a != b
    print("Offline inference using the persisted read-only model cache passed.")


def run(image):
    script = Path(__file__).read_bytes()
    volume = subprocess.check_output(["docker", "volume", "create"], text=True).strip()
    try:
        for phase, access in [("prepare", "rw"), ("verify", "ro")]:
            subprocess.run([
                "docker", "run", "--rm", "-i", "--network", "none", "--pull", "never",
                "--entrypoint", "python", "--cap-drop", "ALL",
                "-v", f"{volume}:{CACHE}:{access}", "-e", "OMP_NUM_THREADS=1",
                "-e", "ARKHAM_OFFLINE_MODE=true", "-e", "HF_HUB_OFFLINE=1",
                "-e", "TRANSFORMERS_OFFLINE=1", "-e", f"ARKHAM_MODEL_CACHE={CACHE}",
                "-e", f"HF_HUB_CACHE={CACHE}", "-e", f"SENTENCE_TRANSFORMERS_HOME={CACHE}",
                image, "-", phase,
            ], input=script, check=True)
    finally:
        subprocess.run(["docker", "volume", "rm", volume], check=True)


if __name__ == "__main__":
    if sys.argv[0] == "-":
        {"prepare": prepare, "verify": verify}[sys.argv[1]]()
    else:
        run(sys.argv[1] if len(sys.argv) > 1 else "shattered:local")
