"""Hugging Face TRL integration for ForgeLab.

Connects verified trajectories to Hugging Face TRL (Transformer Reinforcement
Learning) for supervised fine-tuning and reinforcement learning.

Configuration via environment variables:
    HF_TOKEN - Hugging Face API token
    HF_MODEL_NAME - Model to fine-tune (default: meta-llama/Llama-3.1-8B)
    HF_OUTPUT_DIR - Output directory for saved models

Requires: pip install trl transformers accelerate peft
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from difflib import SequenceMatcher
from hashlib import sha256
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class TRLConfig:
    """Configuration for TRL training."""

    model_name: str = "meta-llama/Llama-3.1-8B"
    output_dir: str = "./trl_output"
    learning_rate: float = 2e-5
    num_train_epochs: int = 3
    per_device_train_batch_size: int = 1
    gradient_accumulation_steps: int = 4
    max_steps: int = 1000
    logging_steps: int = 10
    save_steps: int = 100
    eval_steps: int = 100
    warmup_steps: int = 100
    weight_decay: float = 0.01
    max_prompt_length: int = 1024
    max_completion_length: int = 512
    use_peft: bool = True
    lora_r: int = 16
    lora_alpha: int = 32
    lora_dropout: float = 0.05


@dataclass
class SFTSample:
    """A supervised fine-tuning sample."""

    prompt: str
    completion: str
    reward: float = 0.0


@dataclass
class GRPOTrainingConfig:
    """Bounded settings for GRPO updates from verified trajectory targets."""

    model_name: str
    output_dir: str
    model_revision: str | None = None
    learning_rate: float = 1e-5
    max_steps: int = 10
    num_generations: int = 2
    max_prompt_length: int = 512
    max_completion_length: int = 256
    seed: int = 42


def train_verified_grpo(
    samples: list[dict[str, Any]],
    config: GRPOTrainingConfig,
    *,
    model: Any | None = None,
    processing_class: Any | None = None,
) -> dict[str, Any]:
    """Train with TRL GRPO using verified trajectory actions as reference rewards."""
    if not samples:
        raise ValueError("GRPO training requires verified trajectory samples")
    if config.num_generations < 2:
        raise ValueError("GRPO requires at least two generations per prompt")
    if config.max_steps < 1 or config.learning_rate <= 0:
        raise ValueError("GRPO max_steps and learning_rate must be positive")
    if len(samples) < config.num_generations:
        raise ValueError("GRPO needs at least num_generations verified prompts")

    try:
        from transformers import AutoModelForCausalLM, AutoTokenizer
        from trl import GRPOConfig as HFGRPOConfig
        from trl import GRPOTrainer as HFGRPOTrainer

        import datasets
    except ImportError as exc:
        raise RuntimeError("GRPO training requires the optional 'training' dependencies") from exc

    model, processing_class = _training_resources(config, model, processing_class, AutoModelForCausalLM, AutoTokenizer)
    references: dict[str, list[str]] = {}
    for sample in samples:
        references.setdefault(sample["prompt"], []).append(sample["target_completion"])

    def reference_reward(completions, prompts, **kwargs):
        del kwargs
        rewards = []
        for prompt, completion in zip(prompts, completions):
            if isinstance(completion, list):
                completion = "\n".join(str(message.get("content", "")) for message in completion)
            completion_text = " ".join(str(completion).split())
            target_texts = references.get(str(prompt), [])
            reward = max(
                (SequenceMatcher(None, target_text, completion_text).ratio() for target_text in target_texts),
                default=0.0,
            )
            rewards.append(float(reward))
        return rewards

    output_dir = Path(config.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    dataset_rows = [{"prompt": sample["prompt"]} for sample in samples]
    while len(dataset_rows) % config.num_generations:
        dataset_rows.append(dataset_rows[len(dataset_rows) % len(samples)])
    dataset_type: Any = getattr(datasets, "Dataset")
    dataset = dataset_type.from_list(dataset_rows)
    training_args = HFGRPOConfig(
        output_dir=str(output_dir),
        learning_rate=config.learning_rate,
        max_steps=config.max_steps,
        num_generations=config.num_generations,
        max_prompt_length=config.max_prompt_length,
        max_completion_length=config.max_completion_length,
        per_device_train_batch_size=config.num_generations,
        gradient_accumulation_steps=1,
        logging_steps=1,
        save_strategy="no",
        report_to="none",
        seed=config.seed,
    )
    trainer_kwargs = {
        "model": model,
        "args": training_args,
        "train_dataset": dataset,
        "reward_funcs": reference_reward,
    }
    trainer_kwargs["processing_class"] = processing_class
    trainer = HFGRPOTrainer(**trainer_kwargs)
    train_output = trainer.train()
    trainer.save_model(str(output_dir))

    dataset_digest = sha256(
        json.dumps(
            [
                {key: sample.get(key) for key in ("run_id", "task_id", "seed", "prompt", "target_completion")}
                for sample in samples
            ],
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    return {
        "status": "complete",
        "algorithm": "trl_grpo",
        "model_name": config.model_name,
        "model_revision": _resolved_model_revision(trainer.model, config),
        "trainer_version": package_version("trl"),
        "transformers_version": package_version("transformers"),
        "config": {
            "learning_rate": config.learning_rate,
            "max_steps": config.max_steps,
            "num_generations": config.num_generations,
            "max_prompt_length": config.max_prompt_length,
            "max_completion_length": config.max_completion_length,
            "seed": config.seed,
        },
        "run_ids": [sample["run_id"] for sample in samples],
        "task_ids": sorted({sample["task_id"] for sample in samples}),
        "dataset_digest": dataset_digest,
        "samples": len(samples),
        "training_examples": len(dataset_rows),
        "metrics": getattr(train_output, "metrics", {}),
        "output_dir": str(output_dir),
    }


def _training_resources(config, model, processing_class, auto_model_class, auto_tokenizer_class):
    if processing_class is None:
        if model is not None:
            raise ValueError("processing_class is required when training with an in-memory model")
        processing_class = auto_tokenizer_class.from_pretrained(
            config.model_name,
            revision=config.model_revision,
        )
    processing_class.padding_side = "left"
    if processing_class.pad_token is None:
        if processing_class.eos_token is None:
            raise ValueError("Training tokenizer must define a padding or EOS token")
        processing_class.pad_token = processing_class.eos_token
    if model is None:
        try:
            model = auto_model_class.from_pretrained(
                config.model_name,
                revision=config.model_revision,
                use_safetensors=True,
            )
        except (OSError, ValueError) as exc:
            raise RuntimeError(
                "Model load failed with safe serialization; select a model that provides compatible safetensors weights"
            ) from exc
    return model, processing_class


def _resolved_model_revision(model: Any, config: GRPOTrainingConfig) -> str:
    revision = config.model_revision or getattr(getattr(model, "config", None), "_commit_hash", None)
    return revision or "local-or-unresolved"


def train_verified_sft(
    samples: list[dict[str, Any]],
    config: GRPOTrainingConfig,
    *,
    model: Any | None = None,
    processing_class: Any | None = None,
) -> dict[str, Any]:
    """Supervised fine-tune on verified successful trajectory actions."""
    if not samples:
        raise ValueError("SFT requires verified trajectory samples")
    if config.max_steps < 1 or config.learning_rate <= 0:
        raise ValueError("SFT max_steps and learning_rate must be positive")
    try:
        from transformers import AutoModelForCausalLM, AutoTokenizer
        from trl import SFTConfig, SFTTrainer

        import datasets
    except ImportError as exc:
        raise RuntimeError("SFT training requires the optional 'training' dependencies") from exc

    model, processing_class = _training_resources(config, model, processing_class, AutoModelForCausalLM, AutoTokenizer)
    dataset_type: Any = getattr(datasets, "Dataset")
    dataset = dataset_type.from_list(
        [{"text": f"{sample['prompt']}\n\n{sample['target_completion']}"} for sample in samples]
    )
    output_dir = Path(config.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    training_args = SFTConfig(
        output_dir=str(output_dir),
        learning_rate=config.learning_rate,
        max_steps=config.max_steps,
        per_device_train_batch_size=1,
        gradient_accumulation_steps=1,
        logging_steps=1,
        save_strategy="no",
        report_to="none",
        seed=config.seed,
        max_seq_length=config.max_prompt_length + config.max_completion_length,
        dataset_text_field="text",
        fp16=False,
    )
    trainer = SFTTrainer(
        model=model,
        args=training_args,
        train_dataset=dataset,
        processing_class=processing_class,
    )
    training_result = trainer.train()
    trainer.save_model(str(output_dir))
    return {
        "status": "complete",
        "algorithm": "trl_sft",
        "model_name": config.model_name,
        "model_revision": _resolved_model_revision(trainer.model, config),
        "trainer_version": package_version("trl"),
        "transformers_version": package_version("transformers"),
        "seed": config.seed,
        "learning_rate": config.learning_rate,
        "max_steps": config.max_steps,
        "max_prompt_length": config.max_prompt_length,
        "max_completion_length": config.max_completion_length,
        "run_ids": [sample["run_id"] for sample in samples],
        "task_ids": sorted({sample["task_id"] for sample in samples}),
        "dataset_digest": sha256(
            json.dumps(
                [
                    {"run_id": sample["run_id"], "prompt": sample["prompt"], "target": sample["target_completion"]}
                    for sample in samples
                ],
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest(),
        "samples": len(samples),
        "metrics": getattr(training_result, "metrics", {}),
        "output_dir": str(output_dir),
    }


def train_verified_dpo(
    preference_pairs: list[dict[str, Any]],
    config: GRPOTrainingConfig,
    *,
    model: Any | None = None,
    processing_class: Any | None = None,
) -> dict[str, Any]:
    """Direct preference-optimize explicit same-task pairs of verified runs."""
    if not preference_pairs:
        raise ValueError("DPO requires explicit verified preference pairs")
    if config.max_steps < 1 or config.learning_rate <= 0:
        raise ValueError("DPO max_steps and learning_rate must be positive")
    try:
        from transformers import AutoModelForCausalLM, AutoTokenizer
        from trl import DPOConfig, DPOTrainer

        import datasets
    except ImportError as exc:
        raise RuntimeError("DPO training requires the optional 'training' dependencies") from exc

    model, processing_class = _training_resources(config, model, processing_class, AutoModelForCausalLM, AutoTokenizer)
    dataset_type: Any = getattr(datasets, "Dataset")
    dataset = dataset_type.from_list(
        [
            {"prompt": pair["prompt"], "chosen": pair["chosen"], "rejected": pair["rejected"]}
            for pair in preference_pairs
        ]
    )
    output_dir = Path(config.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    training_args = DPOConfig(
        output_dir=str(output_dir),
        learning_rate=config.learning_rate,
        max_steps=config.max_steps,
        per_device_train_batch_size=1,
        gradient_accumulation_steps=1,
        logging_steps=1,
        save_strategy="no",
        report_to="none",
        seed=config.seed,
        beta=0.1,
        max_prompt_length=config.max_prompt_length,
        max_completion_length=config.max_completion_length,
        max_length=config.max_prompt_length + config.max_completion_length,
        fp16=False,
    )
    trainer = DPOTrainer(
        model=model,
        args=training_args,
        train_dataset=dataset,
        processing_class=processing_class,
    )
    training_result = trainer.train()
    trainer.save_model(str(output_dir))
    return {
        "status": "complete",
        "algorithm": "trl_dpo",
        "model_name": config.model_name,
        "model_revision": _resolved_model_revision(trainer.model, config),
        "trainer_version": package_version("trl"),
        "transformers_version": package_version("transformers"),
        "seed": config.seed,
        "learning_rate": config.learning_rate,
        "max_steps": config.max_steps,
        "max_prompt_length": config.max_prompt_length,
        "max_completion_length": config.max_completion_length,
        "run_ids": sorted(
            {run_id for pair in preference_pairs for run_id in (pair["preferred_run_id"], pair["rejected_run_id"])}
        ),
        "task_ids": sorted({pair["task_id"] for pair in preference_pairs}),
        "dataset_digest": sha256(
            json.dumps(
                [
                    {
                        "preferred_run_id": pair["preferred_run_id"],
                        "rejected_run_id": pair["rejected_run_id"],
                        "prompt": pair["prompt"],
                        "chosen": pair["chosen"],
                        "rejected": pair["rejected"],
                    }
                    for pair in preference_pairs
                ],
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest(),
        "pairs": len(preference_pairs),
        "metrics": getattr(training_result, "metrics", {}),
        "output_dir": str(output_dir),
    }


class TRLTrainer:
    """Hugging Face TRL integration for training on ForgeLab trajectories.

    Converts verified trajectories to SFT (Supervised Fine-Tuning) format
    and trains using TRL library. Falls back gracefully if TRL is not installed.
    """

    def __init__(self, config: TRLConfig | None = None):
        self.config = config or TRLConfig()
        self._available = False
        self._model: Any = None
        self._tokenizer: Any = None
        self._trainer: Any = None

        try:
            import trl  # noqa: F401

            self._available = True
            logger.info("TRL integration available")
        except ImportError:
            logger.warning("TRL not installed. Install with: pip install trl transformers accelerate peft")

    def prepare_sft_dataset(
        self, trajectories: list[dict[str, Any]], output_path: str | None = None
    ) -> list[SFTSample]:
        """Convert trajectories to SFT format.

        Args:
            trajectories: List of trajectory dictionaries.
            output_path: Optional path to save dataset as JSONL.

        Returns:
            List of SFT samples.
        """
        samples = []

        for traj in trajectories:
            steps = traj.get("steps", [])
            if not steps:
                continue

            # Build prompt from task description
            task_desc = traj.get("task_description", "")
            prompt = f"Fix the following bug:\n\n{task_desc}\n\nYour fix:"

            # Build completion from successful tool calls
            completion_parts = []
            for step in steps:
                if step.get("success"):
                    tool = step.get("tool_name", "")
                    tool_input = step.get("tool_input", {})
                    if tool == "write_file":
                        completion_parts.append(f"# {tool_input.get('path', 'file')}\n{tool_input.get('content', '')}")
                    elif tool == "edit_file":
                        completion_parts.append(
                            f"# Edit: {tool_input.get('path', 'file')}\n"
                            f"Replace: {tool_input.get('old_text', '')}\n"
                            f"With: {tool_input.get('new_text', '')}"
                        )

            completion = "\n\n".join(completion_parts) if completion_parts else "# No changes"
            reward = traj.get("reward", 0.0)

            samples.append(SFTSample(prompt=prompt, completion=completion, reward=reward))

        if output_path:
            with open(output_path, "w") as f:
                for sample in samples:
                    f.write(
                        json.dumps(
                            {
                                "prompt": sample.prompt,
                                "completion": sample.completion,
                                "reward": sample.reward,
                            }
                        )
                        + "\n"
                    )
            logger.info("Saved %d SFT samples to %s", len(samples), output_path)

        return samples

    def train_sft(
        self,
        samples: list[SFTSample],
        dataset: Any = None,
    ) -> dict[str, Any]:
        """Train using Supervised Fine-Tuning.

        Args:
            samples: List of SFT samples.
            dataset: Optional Hugging Face dataset.

        Returns:
            Training metrics.
        """
        if not self._available:
            return {"error": "TRL not installed", "samples": len(samples)}

        try:
            from transformers import (
                AutoModelForCausalLM,
                AutoTokenizer,
                TrainingArguments,
            )
            from trl import SFTTrainer

            import datasets

            if dataset is None:
                # Convert samples to HF dataset
                data = [{"text": f"{s.prompt}{s.completion}"} for s in samples]
                dataset_type: Any = getattr(datasets, "Dataset")
                dataset = dataset_type.from_list(data)

            # Load model and tokenizer
            self._tokenizer = AutoTokenizer.from_pretrained(self.config.model_name)
            if self._tokenizer.pad_token is None:
                self._tokenizer.pad_token = self._tokenizer.eos_token

            self._model = AutoModelForCausalLM.from_pretrained(
                self.config.model_name,
                torch_dtype="auto",
                device_map="auto",
            )

            # Training arguments
            training_args = TrainingArguments(
                output_dir=self.config.output_dir,
                learning_rate=self.config.learning_rate,
                num_train_epochs=self.config.num_train_epochs,
                per_device_train_batch_size=self.config.per_device_train_batch_size,
                gradient_accumulation_steps=self.config.gradient_accumulation_steps,
                logging_steps=self.config.logging_steps,
                save_steps=self.config.save_steps,
                warmup_steps=self.config.warmup_steps,
                weight_decay=self.config.weight_decay,
                fp16=True,
                report_to="none",
            )

            # Create trainer
            self._trainer = SFTTrainer(
                model=self._model,
                tokenizer=self._tokenizer,
                train_dataset=dataset,
                dataset_text_field="text",
                max_seq_length=self.config.max_prompt_length + self.config.max_completion_length,
                args=training_args,
            )

            # Train
            metrics = self._trainer.train()

            # Save model
            self._trainer.save_model(self.config.output_dir)

            logger.info("SFT training complete: %s", self.config.output_dir)
            return {
                "status": "complete",
                "output_dir": self.config.output_dir,
                "metrics": {
                    "train_loss": getattr(metrics, "loss", None),
                    "epochs": self.config.num_train_epochs,
                },
            }

        except Exception as e:
            logger.error("SFT training failed: %s", e)
            return {"error": str(e)}

    def train_dpo(
        self,
        preferred_samples: list[SFTSample],
        rejected_samples: list[SFTSample],
    ) -> dict[str, Any]:
        """Train using Direct Preference Optimization.

        Args:
            preferred_samples: Samples with correct fixes.
            rejected_samples: Samples with incorrect fixes.

        Returns:
            Training metrics.
        """
        if not self._available:
            return {
                "error": "TRL not installed",
                "preferred": len(preferred_samples),
                "rejected": len(rejected_samples),
            }

        try:
            from transformers import AutoModelForCausalLM, AutoTokenizer, TrainingArguments
            from trl import DPOTrainer

            import datasets

            # Prepare DPO dataset
            data = []
            for pref, rej in zip(preferred_samples, rejected_samples):
                data.append(
                    {
                        "prompt": pref.prompt,
                        "chosen": pref.completion,
                        "rejected": rej.completion,
                    }
                )

            dataset_type: Any = getattr(datasets, "Dataset")
            dataset = dataset_type.from_list(data)

            self._tokenizer = AutoTokenizer.from_pretrained(self.config.model_name)
            if self._tokenizer.pad_token is None:
                self._tokenizer.pad_token = self._tokenizer.eos_token

            self._model = AutoModelForCausalLM.from_pretrained(
                self.config.model_name,
                torch_dtype="auto",
                device_map="auto",
            )

            training_args = TrainingArguments(
                output_dir=self.config.output_dir,
                learning_rate=self.config.learning_rate,
                per_device_train_batch_size=self.config.per_device_train_batch_size,
                num_train_epochs=self.config.num_train_epochs,
                report_to="none",
            )

            self._trainer = DPOTrainer(
                model=self._model,
                ref_model=None,
                tokenizer=self._tokenizer,
                train_dataset=dataset,
                args=training_args,
                beta=0.1,
                max_prompt_length=self.config.max_prompt_length,
                max_completion_length=self.config.max_completion_length,
            )

            metrics = self._trainer.train()
            self._trainer.save_model(self.config.output_dir)

            return {
                "status": "complete",
                "output_dir": self.config.output_dir,
                "samples": len(data),
            }

        except Exception as e:
            logger.error("DPO training failed: %s", e)
            return {"error": str(e)}

    def get_status(self) -> dict[str, Any]:
        """Get trainer status."""
        return {
            "available": self._available,
            "config": {
                "model_name": self.config.model_name,
                "output_dir": self.config.output_dir,
            },
        }
