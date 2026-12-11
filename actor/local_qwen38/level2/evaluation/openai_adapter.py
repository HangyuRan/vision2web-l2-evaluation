"""Translate the upstream VisualScorer's multimodal call to OpenAI Responses."""
from types import SimpleNamespace


class ResponsesAdapter:
    def __init__(self, client, settings):
        self.client = client
        self.settings = settings
        self.chat = SimpleNamespace(completions=self)

    async def close(self):
        await self.client.close()

    async def create(self, *, model, messages, max_tokens):
        inputs = []
        for message in messages:
            content = []
            for part in message["content"]:
                if part["type"] == "text":
                    content.append({"type": "input_text", "text": part["text"]})
                elif part["type"] == "image_url":
                    url = part["image_url"]["url"]
                    # The upstream scorer labels JPEG prototypes and PNG captures alike.
                    if url.startswith("data:image/png;base64,/9j/"):
                        url = url.replace("image/png", "image/jpeg", 1)
                    content.append({"type": "input_image", "image_url": url,
                                    "detail": self.settings["image_detail"]})
                else:
                    raise ValueError("Unsupported visual input type")
            inputs.append({"role": message["role"], "content": content})
        result = await self.client.responses.create(
            model=model, input=inputs, reasoning={"effort": self.settings["reasoning_effort"]},
            max_output_tokens=self.settings["max_output_tokens"], store=False)
        if result.status != "completed" or not result.output_text:
            raise ValueError("Visual response incomplete or empty")
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=result.output_text))])
