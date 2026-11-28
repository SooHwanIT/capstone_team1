"""처음 실행하는 사람용: 앱이 쓰는 임베딩 모델을 미리 받는다 (run.bat / run.sh 가 부름)

  uv run python scripts/prepare_models.py          # ko-sroberta 는 받고, bge-m3 는 없으면 받을지 물어봄
  uv run python scripts/prepare_models.py --yes    # 묻지 않고 둘 다 받기
  uv run python scripts/prepare_models.py --check  # 받지 않고 상태만 출력 (빠진 모델이 있으면 종료 코드 1)

- ko-sroberta: FAQ 빠른 경로(v18~). 앱도 시작할 때 자동으로 받지만, 여기서 받으면 진행률이 보인다.
- bge-m3: 검색 임베딩 하이브리드(v19~). 앱은 로컬에 있는 모델만 쓰므로(core/retrieval.py) 여기서 받아야 한다.
  안 받으면 앱은 그대로 실행되고, 검색만 임베딩 없이 v14 방식으로 동작한다.
"""
import os
import sys

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

# (모델 ID, 크기, 쓰는 곳, 물어보고 받을지)
MODELS = {
    "ko-sroberta": ("jhgan/ko-sroberta-multitask", "약 0.4GB", "FAQ 빠른 경로 (v18~)", False),
    "bge-m3": ("BAAI/bge-m3", "약 2.3GB", "검색 임베딩 하이브리드 (v19~)", True),
}


def is_cached(model_id):
    """SentenceTransformer 가 local_files_only 로 불러올 수 있을 만큼 받아져 있는지 (설정 파일 + 가중치)"""
    from huggingface_hub import try_to_load_from_cache

    def has(name):
        return isinstance(try_to_load_from_cache(model_id, name), str)

    return has("modules.json") and (has("model.safetensors") or has("pytorch_model.bin"))


def download(model_id):
    """앱과 같은 방식(SentenceTransformer)으로 받아 필요한 파일만 내려받고, 불러와지는지까지 확인"""
    from sentence_transformers import SentenceTransformer
    SentenceTransformer(model_id, device="cpu")


def ask(question):
    try:
        answer = input(f"{question} (y/n) ").strip().lower()
    except EOFError:  # 입력을 받을 수 없는 환경이면 받지 않음
        return False
    return answer in ("y", "yes", "ㅛ", "예", "네")


def main(argv):
    check_only, assume_yes = "--check" in argv, "--yes" in argv
    missing = []
    for name, (model_id, size, used_for, needs_consent) in MODELS.items():
        if is_cached(model_id):
            print(f"  [있음] {name} ({used_for})")
            continue
        if check_only:
            print(f"  [없음] {name} ({used_for}, {size})")
            missing.append(name)
            continue
        if needs_consent and not assume_yes:
            print(f"  [없음] {name}: {used_for}에 쓰는 모델입니다 ({size}).")
            print("         안 받아도 앱은 실행되고, 검색만 임베딩 없이(v14 방식) 동작합니다.")
            if not ask(f"         {name} 을(를) 지금 받을까요?"):
                print(f"  [건너뜀] {name}")
                missing.append(name)
                continue
        print(f"  [받는 중] {name} ({size}) ...")
        try:
            download(model_id)
        except Exception as e:  # 네트워크 끊김 등: 앱은 모델 없이도 실행되므로 실행기를 멈추지 않음
            print(f"  [실패] {name}: {type(e).__name__}: {str(e)[:200]}")
            missing.append(name)
            continue
        print(f"  [완료] {name}")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
