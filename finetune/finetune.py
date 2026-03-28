"""
LoRA Fine-tuning Script for Cynosure

Fine-tunes Qwen3.5-9B on your own trade history using LoRA adapters.
Requires ~6.5GB VRAM (RTX 4070 8GB is sufficient at 4-bit quantization).

Dependencies (install separately):
    pip install unsloth          # fast LoRA on NVIDIA GPUs (preferred)
    pip install transformers peft trl bitsandbytes datasets  # fallback

After fine-tuning:
    1. Adapter saved to finetune/output/
    2. Export to Ollama:  python finetune/finetune.py --export-gguf
    3. Update config.yaml:  llm.model: cynosure-qwen

Usage:
    python finetune/export_training_data.py          # export data first
    python finetune/finetune.py --data finetune/data/trades.jsonl
    python finetune/finetune.py --export-gguf        # build Ollama model
"""

import argparse
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

BASE_MODEL = "Qwen/Qwen2.5-7B-Instruct"
OUTPUT_DIR = "finetune/output"
MERGED_DIR = "finetune/merged"
GGUF_PATH = "finetune/cynosure-qwen.gguf"
OLLAMA_MODEL_NAME = "cynosure-qwen"

LORA_CONFIG = {
    "r": 16,
    "lora_alpha": 32,
    "target_modules": ["q_proj", "v_proj", "k_proj", "o_proj"],
    "lora_dropout": 0.05,
    "bias": "none",
}

TRAINING_CONFIG = {
    "num_train_epochs": 3,
    "per_device_train_batch_size": 2,
    "gradient_accumulation_steps": 4,
    "learning_rate": 2e-4,
    "warmup_ratio": 0.05,
    "lr_scheduler_type": "cosine",
    "fp16": True,
    "logging_steps": 10,
    "save_steps": 50,
    "output_dir": OUTPUT_DIR,
}


def load_dataset(data_path: str) -> list[dict]:
    records = []
    with open(data_path) as f:
        for line in f:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    print(f"Loaded {len(records)} training examples from {data_path}")
    return records


def format_prompt(record: dict) -> str:
    """Format Alpaca-style record as Qwen chat template."""
    return (
        f"<|im_start|>system\n{record['instruction']}<|im_end|>\n"
        f"<|im_start|>user\n{record['input']}<|im_end|>\n"
        f"<|im_start|>assistant\n{record['output']}<|im_end|>"
    )


def finetune_with_unsloth(records: list[dict]):
    """Primary path: unsloth for fast 4-bit LoRA on RTX 4070."""
    try:
        from unsloth import FastLanguageModel
    except ImportError:
        print("unsloth not installed — falling back to transformers+PEFT.")
        return finetune_with_transformers(records)

    print(f"Loading {BASE_MODEL} with unsloth (4-bit)...")
    model, tokenizer = FastLanguageModel.from_pretrained(
        model_name=BASE_MODEL,
        max_seq_length=2048,
        load_in_4bit=True,
    )

    model = FastLanguageModel.get_peft_model(
        model,
        r=LORA_CONFIG["r"],
        target_modules=LORA_CONFIG["target_modules"],
        lora_alpha=LORA_CONFIG["lora_alpha"],
        lora_dropout=LORA_CONFIG["lora_dropout"],
        bias=LORA_CONFIG["bias"],
        use_gradient_checkpointing=True,
    )

    from trl import SFTTrainer
    from transformers import TrainingArguments
    from datasets import Dataset

    dataset = Dataset.from_dict({"text": [format_prompt(r) for r in records]})

    trainer = SFTTrainer(
        model=model,
        tokenizer=tokenizer,
        train_dataset=dataset,
        dataset_text_field="text",
        max_seq_length=2048,
        args=TrainingArguments(**TRAINING_CONFIG),
    )

    print("Training...")
    trainer.train()

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    model.save_pretrained(OUTPUT_DIR)
    tokenizer.save_pretrained(OUTPUT_DIR)
    print(f"Adapter saved to {OUTPUT_DIR}/")


def finetune_with_transformers(records: list[dict]):
    """Fallback: standard HuggingFace PEFT."""
    try:
        from transformers import AutoModelForCausalLM, AutoTokenizer, TrainingArguments
        from peft import LoraConfig, get_peft_model, TaskType
        from trl import SFTTrainer
        from datasets import Dataset
        import torch
    except ImportError as e:
        print(f"Missing: {e}")
        print("pip install transformers peft trl bitsandbytes datasets")
        sys.exit(1)

    print(f"Loading {BASE_MODEL}...")
    tokenizer = AutoTokenizer.from_pretrained(BASE_MODEL)
    model = AutoModelForCausalLM.from_pretrained(
        BASE_MODEL,
        load_in_4bit=True,
        device_map="auto",
        torch_dtype=torch.float16,
    )

    peft_config = LoraConfig(task_type=TaskType.CAUSAL_LM, **LORA_CONFIG)
    model = get_peft_model(model, peft_config)
    model.print_trainable_parameters()

    dataset = Dataset.from_dict({"text": [format_prompt(r) for r in records]})

    SFTTrainer(
        model=model,
        tokenizer=tokenizer,
        train_dataset=dataset,
        dataset_text_field="text",
        max_seq_length=2048,
        args=TrainingArguments(**TRAINING_CONFIG),
    ).train()

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    model.save_pretrained(OUTPUT_DIR)
    tokenizer.save_pretrained(OUTPUT_DIR)
    print(f"Adapter saved to {OUTPUT_DIR}/")


def merge_adapter():
    """Merge LoRA adapter into base model weights (needed before GGUF export)."""
    print("Merging adapter with base model...")
    try:
        from unsloth import FastLanguageModel
        model, tokenizer = FastLanguageModel.from_pretrained(OUTPUT_DIR, load_in_4bit=True)
        model.save_pretrained_merged(MERGED_DIR, tokenizer, save_method="merged_16bit")
    except ImportError:
        from peft import PeftModel
        from transformers import AutoModelForCausalLM, AutoTokenizer
        base = AutoModelForCausalLM.from_pretrained(BASE_MODEL)
        model = PeftModel.from_pretrained(base, OUTPUT_DIR).merge_and_unload()
        model.save_pretrained(MERGED_DIR)
        AutoTokenizer.from_pretrained(OUTPUT_DIR).save_pretrained(MERGED_DIR)
    print(f"Merged model → {MERGED_DIR}/")


def export_to_gguf():
    """Convert merged model to GGUF and import into Ollama."""
    if not os.path.isdir(MERGED_DIR):
        merge_adapter()

    llama_cpp_path = os.environ.get("LLAMA_CPP_PATH", "llama.cpp")
    convert_script = os.path.join(llama_cpp_path, "convert_hf_to_gguf.py")

    if not os.path.exists(convert_script):
        print(
            f"\nllama.cpp not found at: {llama_cpp_path}\n"
            f"Clone it:  git clone https://github.com/ggerganov/llama.cpp\n"
            f"Then set:  export LLAMA_CPP_PATH=/path/to/llama.cpp\n"
            f"And rerun: python finetune/finetune.py --export-gguf"
        )
        return

    merged_abs = os.path.abspath(MERGED_DIR)
    gguf_abs = os.path.abspath(GGUF_PATH)

    result = subprocess.run(
        [sys.executable, convert_script, merged_abs,
         "--outfile", gguf_abs, "--outtype", "q4_k_m"],
        check=False,
    )

    if result.returncode != 0 or not os.path.exists(gguf_abs):
        print("GGUF conversion failed. Check llama.cpp installation.")
        return

    print(f"GGUF model → {GGUF_PATH}")

    modelfile_path = "finetune/Modelfile"
    with open(modelfile_path, "w") as mf:
        mf.write(
            f'FROM {gguf_abs}\n\n'
            f'SYSTEM """You are Cynosure, an AI trading analyst.\n'
            f'Fine-tuned on real paper trading outcomes.\n'
            f'Output trade decisions as JSON with action, confidence, signals_aligned, reasoning."""\n\n'
            f'PARAMETER temperature 0.1\n'
            f'PARAMETER num_ctx 8192\n'
            f'PARAMETER num_predict 2048\n'
        )

    print(f"\nImport into Ollama:")
    print(f"  ollama create {OLLAMA_MODEL_NAME} -f {modelfile_path}")
    print(f"\nThen update config.yaml:  llm.model: {OLLAMA_MODEL_NAME}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Fine-tune Qwen on Cynosure trade history")
    parser.add_argument("--data", default="finetune/data/trades.jsonl")
    parser.add_argument("--export-gguf", action="store_true",
                        help="Merge adapter and export GGUF for Ollama")
    args = parser.parse_args()

    if args.export_gguf:
        export_to_gguf()
    else:
        if not os.path.exists(args.data):
            print(f"Training data not found: {args.data}")
            print("Run first: python finetune/export_training_data.py")
            sys.exit(1)
        records = load_dataset(args.data)
        if len(records) < 20:
            print(f"Only {len(records)} examples — need at least 20.")
            sys.exit(1)
        finetune_with_unsloth(records)
