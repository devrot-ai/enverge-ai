"""Tests for verified trajectory selection and GRPO weight updates."""

import json
import os

import pytest

from forge.db.models import JobRecord, RunRecord, TaskRecord, get_database_url, get_session, init_db
from forge.training.data import prepare_verified_dpo_pairs, prepare_verified_grpo_samples

os.environ.setdefault("USE_TF", "0")


def _training_record(*, run_id, task_id, passed=1, verified=True, task_metadata=None):
    run = RunRecord(
        run_id=run_id,
        task_id=task_id,
        agent_id="test-agent",
        status="completed",
        passed=passed,
        verification_json=json.dumps({"passed": verified}),
        trajectory_json=json.dumps(
            {
                "steps": [
                    {
                        "tool_name": "write_file",
                        "tool_arguments": {"path": "fix.py", "content": "return 1"},
                    }
                ]
            }
        ),
        metadata_json=json.dumps({"seed": 13}),
    )
    task = TaskRecord(
        task_id=task_id,
        category="bug_repair",
        description=f"Fix {task_id}",
        metadata_json=json.dumps({"metadata": task_metadata or {}}),
    )
    return run, task


def test_training_selection_requires_verified_passed_runs_and_excludes_holdout():
    records = [
        _training_record(run_id="passed", task_id="train"),
        _training_record(run_id="failed", task_id="failed", passed=0),
        _training_record(run_id="unverified", task_id="unverified", verified=False),
        _training_record(run_id="holdout", task_id="holdout", task_metadata={"split": "test"}),
        _training_record(run_id="explicit-holdout", task_id="explicit-holdout"),
    ]

    samples = prepare_verified_grpo_samples(records, held_out_task_ids={"explicit-holdout"})

    assert [sample["run_id"] for sample in samples] == ["passed"]
    assert samples[0]["task_id"] == "train"
    assert samples[0]["seed"] == 13
    assert '"tool": "write_file"' in samples[0]["target_completion"]


def test_training_selection_rejects_missing_trajectory_actions():
    run, task = _training_record(run_id="empty", task_id="empty")
    run.trajectory_json = json.dumps({"steps": []})

    assert prepare_verified_grpo_samples([(run, task)]) == []


def test_dpo_pairs_require_same_task_verified_non_holdout_runs():
    rejected_run, rejected_task = _training_record(run_id="rejected", task_id="task-1")
    rejected_run.trajectory_json = json.dumps(
        {"steps": [{"tool_name": "write_file", "tool_arguments": {"path": "fix.py", "content": "return 2"}}]}
    )
    records = [
        _training_record(run_id="preferred", task_id="task-1"),
        (rejected_run, rejected_task),
        _training_record(run_id="same-completion", task_id="task-1"),
        _training_record(run_id="other-task", task_id="task-2"),
        _training_record(run_id="held-out", task_id="test-task", task_metadata={"split": "test"}),
    ]
    preferences = [
        {"preferred_run_id": "preferred", "rejected_run_id": "rejected"},
        {"preferred_run_id": "preferred", "rejected_run_id": "same-completion"},
        {"preferred_run_id": "preferred", "rejected_run_id": "other-task"},
        {"preferred_run_id": "preferred", "rejected_run_id": "held-out"},
    ]

    pairs = prepare_verified_dpo_pairs(records, preferences)

    assert len(pairs) == 1
    assert pairs[0]["preferred_run_id"] == "preferred"
    assert pairs[0]["rejected_run_id"] == "rejected"
    assert pairs[0]["task_id"] == "task-1"


def _tiny_model_bundle():
    torch = pytest.importorskip("torch")
    pytest.importorskip("trl")
    pytest.importorskip("datasets")
    transformers = pytest.importorskip("transformers")
    tokenizers = pytest.importorskip("tokenizers")

    torch.manual_seed(19)
    vocab = {"[PAD]": 0, "[UNK]": 1, "Repair": 2, "task": 3, "zero": 4, "one": 5}
    backend = tokenizers.Tokenizer(tokenizers.models.WordLevel(vocab, unk_token="[UNK]"))
    backend.pre_tokenizer = tokenizers.pre_tokenizers.Whitespace()
    tokenizer = transformers.PreTrainedTokenizerFast(
        tokenizer_object=backend,
        unk_token="[UNK]",
        eos_token="[PAD]",
    )
    model = transformers.GPT2LMHeadModel(
        transformers.GPT2Config(
            vocab_size=len(vocab),
            n_positions=32,
            n_ctx=32,
            n_embd=16,
            n_layer=1,
            n_head=2,
            bos_token_id=1,
            eos_token_id=0,
            pad_token_id=0,
        )
    )
    return torch, model, tokenizer


@pytest.mark.integration
def test_trl_grpo_updates_a_tiny_local_model(tmp_path):
    torch, model, tokenizer = _tiny_model_bundle()

    from forge.training.trl_integration import GRPOTrainingConfig, train_verified_grpo

    initial_parameters = [parameter.detach().clone() for parameter in model.parameters()]
    samples = [
        {
            "prompt": "Repair task zero",
            "target_completion": "return zero",
            "run_id": "run-0",
            "task_id": "task-0",
            "seed": 13,
        },
        {
            "prompt": "Repair task one",
            "target_completion": "return one",
            "run_id": "run-1",
            "task_id": "task-1",
            "seed": 17,
        },
    ]

    result = train_verified_grpo(
        samples,
        GRPOTrainingConfig(
            model_name="tiny-local-test-model",
            output_dir=str(tmp_path / "trained-model"),
            max_steps=1,
            num_generations=2,
            max_prompt_length=8,
            max_completion_length=3,
            learning_rate=1e-3,
            seed=19,
        ),
        model=model,
        processing_class=tokenizer,
    )

    assert result["algorithm"] == "trl_grpo"
    assert result["run_ids"] == ["run-0", "run-1"]
    assert any(not torch.equal(before, after) for before, after in zip(initial_parameters, model.parameters()))
    assert (tmp_path / "trained-model" / "config.json").exists()


@pytest.mark.integration
def test_worker_processes_queued_grpo_and_persists_trained_artifact(tmp_path, monkeypatch):
    torch, model, tokenizer = _tiny_model_bundle()
    database_url = get_database_url(tmp_path / "grpo-worker.db")
    artifact_root = tmp_path / "artifacts"
    monkeypatch.setenv("FORGELAB_DATABASE_URL", database_url)
    monkeypatch.setenv("FORGELAB_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("FORGELAB_ARTIFACT_STORE", "local")
    monkeypatch.setenv("FORGELAB_ARTIFACT_DIR", str(artifact_root))
    init_db(database_url).close()

    training_records = [
        _training_record(run_id="run-train-0", task_id="train-0"),
        _training_record(run_id="run-train-1", task_id="train-1"),
        _training_record(run_id="run-holdout", task_id="holdout", task_metadata={"split": "test"}),
        _training_record(run_id="run-failed", task_id="failed", passed=0, verified=False),
    ]
    job_id = "job-grpo-worker-e2e"
    payload = {
        "algorithm": "grpo",
        "run_ids": [run.run_id for run, _ in training_records],
        "held_out_task_ids": [],
        "model_name": "tiny-local-test-model",
        "model_revision": None,
        "learning_rate": 1e-3,
        "max_steps": 1,
        "num_generations": 2,
        "max_prompt_length": 8,
        "max_completion_length": 3,
        "seed": 19,
    }
    session = get_session(database_url)
    try:
        for run, task in training_records:
            session.add(task)
            session.add(run)
        session.add(
            JobRecord(
                job_id=job_id,
                job_type="grpo_train",
                status="queued",
                payload_json=json.dumps(payload),
                max_attempts=1,
            )
        )
        session.commit()
    finally:
        session.close()

    initial_parameters = [parameter.detach().clone() for parameter in model.parameters()]
    from forge.jobs import worker
    from forge.training.trl_integration import train_verified_grpo

    def train_with_local_fixture(samples, config):
        return train_verified_grpo(samples, config, model=model, processing_class=tokenizer)

    monkeypatch.setattr(worker, "train_verified_grpo", train_with_local_fixture)
    result = worker.process_job(job_id)

    assert result["status"] == "succeeded"
    assert any(not torch.equal(before, after) for before, after in zip(initial_parameters, model.parameters()))
    session = get_session(database_url)
    try:
        job = session.query(JobRecord).filter_by(job_id=job_id).one()
        persisted_result = json.loads(job.result_json)
        assert job.status == "succeeded"
        assert job.attempts == 1
        assert set(persisted_result["run_ids"]) == {"run-train-0", "run-train-1"}
        assert persisted_result["model_uri"].startswith("file:")
    finally:
        session.close()

    model_artifacts = artifact_root / "models" / job_id
    assert (model_artifacts / "config.json").exists()
    assert any(path.is_file() and path.name != "config.json" for path in model_artifacts.iterdir())


@pytest.mark.integration
def test_trl_sft_updates_a_tiny_local_model(tmp_path):
    torch, model, tokenizer = _tiny_model_bundle()
    from forge.training.trl_integration import GRPOTrainingConfig, train_verified_sft

    initial_parameters = [parameter.detach().clone() for parameter in model.parameters()]
    result = train_verified_sft(
        [
            {
                "prompt": "Repair task zero",
                "target_completion": "return zero",
                "run_id": "run-0",
                "task_id": "task-0",
                "seed": 13,
            }
        ],
        GRPOTrainingConfig(
            model_name="tiny-local-test-model",
            output_dir=str(tmp_path / "sft-model"),
            max_steps=1,
            max_prompt_length=8,
            max_completion_length=3,
            learning_rate=1e-3,
            seed=19,
        ),
        model=model,
        processing_class=tokenizer,
    )

    assert result["algorithm"] == "trl_sft"
    assert any(not torch.equal(before, after) for before, after in zip(initial_parameters, model.parameters()))
    assert (tmp_path / "sft-model" / "config.json").exists()


@pytest.mark.integration
def test_trl_dpo_updates_a_tiny_local_model(tmp_path):
    torch, model, tokenizer = _tiny_model_bundle()
    from forge.training.trl_integration import GRPOTrainingConfig, train_verified_dpo

    initial_parameters = [parameter.detach().clone() for parameter in model.parameters()]
    result = train_verified_dpo(
        [
            {
                "prompt": "Repair task zero",
                "chosen": "return zero",
                "rejected": "return one",
                "preferred_run_id": "run-chosen",
                "rejected_run_id": "run-rejected",
                "task_id": "task-0",
            }
        ],
        GRPOTrainingConfig(
            model_name="tiny-local-test-model",
            output_dir=str(tmp_path / "dpo-model"),
            max_steps=1,
            max_prompt_length=8,
            max_completion_length=3,
            learning_rate=1e-3,
            seed=19,
        ),
        model=model,
        processing_class=tokenizer,
    )

    assert result["algorithm"] == "trl_dpo"
    assert result["run_ids"] == ["run-chosen", "run-rejected"]
    assert any(not torch.equal(before, after) for before, after in zip(initial_parameters, model.parameters()))
    assert (tmp_path / "dpo-model" / "config.json").exists()
