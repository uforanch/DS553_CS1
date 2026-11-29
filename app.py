import gradio as gr
import torch
import spaces
import os, re, time, json
from huggingface_hub import InferenceClient, get_token, HfApi
from transformers import pipeline, AutoTokenizer
from prometheus_client import start_http_server, Counter, Summary, Gauge, Info
from google import genai
from google.genai import types
from google.oauth2 import service_account

# --- Prometheus metrics ---
REQUEST_COUNTER = Counter('app_requests_total', 'Total number of requests')
SUCCESSFUL_REQUESTS = Counter('app_successful_requests_total', 'Total number of successful requests')
FAILED_REQUESTS = Counter('app_failed_requests_total', 'Total number of failed requests')
REQUEST_DURATION = Summary('app_request_duration_seconds', 'Time spent processing request')

# how many concurrent requests your app is handling right now. 
IN_FLIGHT_REQUESTS = Gauge('app_in_flight_requests', 'Current number of in-flight requests')

# Token counter to see the usage of our application
TOKENS = Counter('app_llm_tokens_total', 'Tokens used', ['type'])  # type = input/output
MODEL_INFO = Info('app_model', 'Model being served')

# Health Signals for our Application
MODEL_LOADED = Gauge('app_model_loaded', '1 if model is loaded')
LAST_SUCCESS = Gauge('app_last_success_timestamp_seconds', 'Unix time of last success')

#google creds
sa_json = os.getenv("GOOGLE_SA_JSON")
G_CREDS = None
if sa_json:  # running on AWS: the key's JSON text is in the env var
    G_CREDS = service_account.Credentials.from_service_account_info(
        json.loads(sa_json),
        scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )

LOCAL_MODEL = "Qwen/Qwen3-0.6B"
REMOTE_MODEL = "Qwen/Qwen3.8-27B"
GOOGLE_MODEL = "gemini-3.8-flash" #qwen wont work with this setup apparently

# Pinned provider: the auto-selected one rejects the enable_thinking switch,
# and with thinking on the model can burn the whole token budget before answering.
# https://huggingface.co/docs/inference-providers/en/index
REMOTE_PROVIDER = "deepinfra"

MODEL_INFO.info({    'remote_model': REMOTE_MODEL, 'remote_provider': REMOTE_PROVIDER, 'local_model': LOCAL_MODEL,})

# Fallback counter for when a user cannot access the Remote Model
FALLBACKS = Counter('app_fallback_to_local_total', 'Times the remote model failed and local was used')


DEFAULT_SYSTEM_MESSAGE = """You are a Expert daily planning assistant.\
    Given a list of tasks and the time window the user has avaailable build a realistic, well-ordered and planned schedule\
        
        For all tasks, descide:
        1. When during the day the task should take place.
        2. The level of focus and effort that is demanded.
        3. a Start and end time.
        
        If a task is not able to fit within the associated time window suggest a new option or ask the user what is of least importance."""


_pipe=None

#Claude put in that we need to check if cuda is possible
# - should have noticed this
#nji
def get_pipe():
    global _pipe
    if _pipe is None:
        _pipe = pipeline(
            "text-generation",
            model=LOCAL_MODEL,
            dtype="auto",
            device="cuda" if torch.cuda.is_available() else "cpu",
        )
        MODEL_LOADED.set(1)
    return _pipe


#Also a claude addition - nji
'''
def resolve_hf_token(oauth_token):
    tok = getattr(oauth_token, "token", None)
    if tok and tok.startswith("hf_"):
        return tok
    return os.environ.get("HF_TOKEN") or get_token()
'''
# Recreating Validate_hf_token from professors Case Study 2 Demo
def resolve_hf_token(hf_token):
    if hf_token and hf_token.strip():
        return hf_token.strip()
    return os.environ.get("HF_TOKEN") or get_token()

# Professors validate_hf_token function
def validate_hf_token(hf_token):
    if not hf_token or not hf_token.strip():
        return "⚠️ Enter a Hugging Face token."

    try:
        account = HfApi(token=hf_token.strip()).whoami()
        username = account.get("name", "unknown user")
        return f"Valid Hugging Face token for **{username}**."
    except Exception:
        return (
            "The token could not be validated. "
        )



tokenizer = AutoTokenizer.from_pretrained(LOCAL_MODEL)


fancy_css = """
.gradio-container {
    width: 96% !important;
    max-width: none !important;
}
#app-title {
    text-align: center;
    margin-bottom: 4px;
}
#app-subtitle {
    text-align: center;
    color: var(--body-text-color-subdued);
    margin-bottom: 24px;
}
#chat-container {
    width: 100%;
    border: 1px solid var(--border-color-primary);
    border-radius: 12px;
    padding: 16px;
    box-shadow: 0 2px 8px rgba(0, 0, 0, 0.06);
}
#model-note {
    font-size: 0.9em;
    color: var(--body-text-color-subdued);
    margin-top: 8px;
}
@media (max-width: 768px) {
    .gradio-container {
        width: 98% !important;
    }
    #chat-container {
        padding: 8px;
    }
}
"""

def build_planning_prompt(tasks_text, start_time, end_time, notes):
    notes = notes.strip() if notes else "None"
    return f"""My Available time today is from {start_time} to {end_time}.
    
    The tasks I need to complete today\
    {tasks_text.strip()}
    
    Additional Notes {notes}
    
    Build my schedule for today
    """

def _extract_local_response(outputs):
    generated = outputs[0]["generated_text"]

    if isinstance(generated, list) and generated:
        last_turn = generated[-1]
        content = last_turn.get("content", "") if isinstance(last_turn, dict) else str(last_turn)
    else:
        content = str(generated)

    content = content.strip()
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL)
    if "<think>" in content:  # unclosed => whole budget went to thinking
        content = ""
    content = content.strip()

    if not content:
        return (
            "⚠️ The local model didn't return any text — it likely spent its "
            "whole token budget \"thinking\" before writing an answer. Try "
            "raising **Max new tokens** in Advanced settings, or click "
            "Generate again."
        )

    return content


@spaces.GPU
def local_generate(
    messages,
    max_tokens,
    temperature,
    top_p,
):

    prompt = tokenizer.apply_chat_template(
        messages,
        tokenize=False,
        add_generation_prompt=True,
        enable_thinking=False,
    )
    outputs = get_pipe()(
        prompt,
        max_new_tokens=max_tokens,
        do_sample=True,
        temperature=temperature,
        top_p=top_p,
        return_full_text=False,
    )
    return _extract_local_response(outputs)

def count_tokens(text):
    return len(tokenizer.encode(text))

def plan_schedule(
    tasks_text,
    start_time,
    end_time,
    notes,
    system_message,
    max_tokens,
    temperature,
    top_p,
    use_client,
    hf_token,
):
    if not tasks_text or not tasks_text.strip():
        yield " Please Enter a task you want to complete today"
        return
    if not start_time or not start_time.strip() or not end_time or not end_time.strip():
        yield " Please input both a start and end time for your day"
        return

    messages = [{"role": "system", "content": system_message},
                {
                    "role": "user",
                    "content":build_planning_prompt(tasks_text, start_time, end_time, notes),
                },
            ]

    # updated to expose information for Prometheus
    REQUEST_COUNTER.inc()
    IN_FLIGHT_REQUESTS.inc()
    start_t = time.perf_counter()
    TOKENS.labels(type="input").inc(sum(count_tokens(m["content"]) for m in messages))
    response = ""

    # Updated to work with our new metrics for Prometheus monitoring
    
    try:  # OUTER try: did the request succeed overall? (for metrics)
        try:  # INNER try: your existing remote -> local fallback logic
            print("[MODE] api")
            gr.Info("Generating")
            if use_client=="Local Model":
                raise Exception("Using local model")
            if use_client == "Huggingface Remote Client":
                token = resolve_hf_token(hf_token)
                if not token:
                    yield (
                        "⚠️ No Hugging Face token available. Paste your token in the sidebar, "
                        "or use the local model."
                    )
                    raise Exception("⚠️ No Hugging Face token available")
                client = InferenceClient(
                    token=token,
                    model=f"{REMOTE_MODEL}:{REMOTE_PROVIDER}",
                    timeout=30,
                )

                for chunk in client.chat_completion(
                    messages,
                    max_tokens=max_tokens,
                    stream=True,
                    temperature=temperature,
                    top_p=top_p,
                    extra_body={"chat_template_kwargs": {"enable_thinking": False}},
                ):
                    choices = chunk.choices
                    piece = ""
                    if len(choices) and choices[0].delta.content:
                        piece = choices[0].delta.content
                    response += piece
                    print(response)
                    yield response

                if not response.strip():
                    raise Exception("Remote model returned no text")
            elif use_client=="Google Gemini Remote Client":
                #doing this so this part is resilient to changes
                #messages
                user_content = None
                system_instruction = None
                for m in messages:
                    if m["role"] == "user":
                        user_content = m["content"]
                    elif m["role"] == "system":
                        system_instruction = m["content"]

                client = genai.Client(
                    vertexai=True,
                    project="ds553-2026-514716",
                    location="global",
                    http_options=types.HttpOptions(api_version="v1"),
                    credentials=G_CREDS,
                )
                for chunk in client.models.generate_content_stream(
                    model=GOOGLE_MODEL,
                    contents=user_content,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        temperature=temperature,
                        top_p=top_p,
                        thinking_config=types.ThinkingConfig(
                            thinking_level=types.ThinkingLevel.LOW,
                        ),
                        max_output_tokens=max_tokens,
                    ),
                ):
                    if chunk.text:
                        response += chunk.text
                    print(response)
                    yield response

                if not response.strip():
                    raise Exception("Remote model returned no text")



        except Exception as e:
            # Remote failed (or local was chosen) -> fall back to local model
            print("[MODE] local")
            if use_client!="Local Model":
                FALLBACKS.inc()
            gr.Warning("USING LOCAL: \n" + str(e))
            gr.Info("Generating")
            response = local_generate(
                messages,
                max_tokens,
                temperature,
                top_p,
            )
            print(response)
            yield response

        # --- Metrics: success (only reached if remote OR local worked) ---
        TOKENS.labels(type="output").inc(count_tokens(response))
        SUCCESSFUL_REQUESTS.inc()
        LAST_SUCCESS.set_to_current_time()

    except Exception:
        # Only reached if the local fallback ALSO failed
        FAILED_REQUESTS.inc()
        raise

    finally:
        # Always runs, success or failure
        IN_FLIGHT_REQUESTS.dec()
        REQUEST_DURATION.observe(time.perf_counter() - start_t)


def build_demo():
    with gr.Blocks(css=fancy_css) as demo:

        gr.Markdown(
            "# AI Task Planner",
            elem_id="app-title",
        )

        gr.Markdown(
            "List the tasks you want to complete today and get a ordered schedule to help you complete them!",
            elem_id="app-subtitle",
        )
                # Token entry immediately below the header (replaces gr.LoginButton and gr.OAuthToken)
        # Copied from Professors Case Study two. Trying to fix error with Huggingface Token Auth
        with gr.Row():
            hf_token_input = gr.Textbox(
                label="Hugging Face Token",
                placeholder="hf_...",
                type="password",
                scale=4,
            )

            validate_button = gr.Button(
                "Validate Token",
                scale=1,
            )

        token_status = gr.Markdown()
        
        # AI Generated code from Claude Code. - Stephen Prompt: This is my code for a project... complete the prompt section and dialog for my AI Planning App.
        with gr.Column(elem_id="chat-container"):
            with gr.Row():
                with gr.Column(scale=1):
                    tasks_input = gr.Textbox(
                        label="Today's Tasks",
                        placeholder=(
                            "Class Project\n"
                            "Gym\n"
                            "Groccery Shopping\n"
                        ),
                        lines=8,
                    )
                    with gr.Row():
                     start_time_input = gr.Textbox(
                        label="Day starts at",
                        value="9:00 AM",
                        )
                    end_time_input = gr.Textbox(
                            label="Day ends at",
                            value="6:00 PM",)
                    notes_input = gr.Textbox(
                            label="Notes / priorities (optional)",
                            placeholder="e.g. essay is due tomorrow, I'm most focused in the morning, need a lunch break",
                            lines=2,
                    )

                    with gr.Accordion("Advanced settings", open=False):
                        system_message_input = gr.Textbox(
                            value=DEFAULT_SYSTEM_MESSAGE,
                            label="System message",
                            lines=6,
                        )
                        max_tokens_input = gr.Slider(
                            minimum=1,
                            maximum=2048,
                            value=768,
                            step=1,
                            label="Max new tokens",
                        )
                        temperature_input = gr.Slider(
                            minimum=0.1,
                            maximum=2.0,
                            value=0.7,
                            step=0.1,
                            label="Temperature",
                        )
                        top_p_input = gr.Slider(
                            minimum=0.1,
                            maximum=1.0,
                            value=0.95,
                            step=0.05,
                            label="Top-p (nucleus sampling)",
                        )
                        use_client = gr.Dropdown(choices=["Huggingface Remote Client", "Google Gemini Remote Client", "Local Model"], value="Google Gemini Remote Client")
                    generate_button = gr.Button("Generate My Plan", variant="primary")

                with gr.Column(scale=1):
                    plan_output = gr.Markdown(label="Your schedule")

            gr.Markdown(
                "Use **Advanced settings** to switch between the API model and the "
                "locally executed model, or to tweak generation settings.",
                elem_id="model-note",
            )

        generate_button.click(
            fn=plan_schedule,
            inputs=[
                tasks_input,
                start_time_input,
                end_time_input,
                notes_input,
                system_message_input,
                max_tokens_input,
                temperature_input,
                top_p_input,
                use_client,
                hf_token_input,
            ],
            outputs=plan_output,
        )

        validate_button.click(
            fn=validate_hf_token,
            inputs=hf_token_input,
            outputs=token_status,
            api_visibility="private",
        )
        
        return demo


if __name__ == "__main__":
    start_http_server(8000)
    build_demo().queue().launch(server_name="0.0.0.0", server_port=7860, share=True)

