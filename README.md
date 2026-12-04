# SlideDesk

SlideDesk indexes a folder full of `.pptx` files (and sub-folders), 
allowing you to browse everything in a touch-friendly browser GUI.
It also comes with a similar-slide search based on modern vision language models, allowing you to rediscover slides and build slide decks efficiently.

![](docs/images/slidedesk_short.gif)

## Install

It is recommended to install SlideDesk in a [conda-forge](https://conda-forge.org/download/) environment.

```bash
pip install slidedesk
```

### Additional requirements

* Works on Windows only
* Requires Microsoft PowerPoint installed (used for copying slides to the clipboard and re-saving exports)
* Slide images are rendered directly from `.pptx` files by [render-pptx](https://pypi.org/project/render-pptx/); no PDF export or Poppler is needed

## Usage

```bash
slidedesk /path/to/folder
```

**Note:** If you run this for the first time on a folder that contains many slide decks, 
the initial scan may take hours depending on your computer. You will slide decks once they are scanned and a progress bar in the top right corner shows how far scanning and embedding are done.

Alternatively, navigate to the folder and run SlideDesk from there:
```bash
cd /path/to/folder
slidedesk .
```

This creates (or opens) a `.slidedesk/slidedesk.db` SQLite project file inside the folder,
starts scanning it for `.pptx` files in the background, and opens a browser GUI at
`http://127.0.0.1:5000`. You can also make it use a different port using the 
`--port 8989` option.

To browse decks already stored in `slidedesk.db` without scanning folders for
changes or new decks:

```bash
slidedesk /path/to/folder --no-scan
```

This disables startup and recurring folder scans.
The background embedding worker is also stopped in this mode. You can still
explicitly refresh an individual indexed deck from the GUI.

### Background scan process

The GUI server itself does not scan or compute embeddings. Unless `--no-scan` is
given, it starts a second `slidedesk` process with `--scan-only`, which runs only
the recurring folder scan and the embedding worker (no web server). The GUI still
shows embedding progress, since both processes share `slidedesk.db`. When the GUI
process exits, it signals the scan process to shut down (Ctrl+Break on Windows,
SIGTERM elsewhere) and kills it if it does not stop within 30 seconds.

You can also run the scan process on its own:

```bash
slidedesk /path/to/folder --scan-only --scan-interval 5
```

## How it works under the hood 

SlideDesk downloads models from Hugging Face on first use, to run them locally
Hence, it does not need an API key or an OpenAI-compatible server.

* Slide texts are embedded using the [intfloat/multilingual-e5-large-instruct](https://huggingface.co/intfloat/multilingual-e5-large-instruct) model. Thanks to this, you can search for terms 
such as "image filtering" and it may find slides about "image processsing", too.

* Slide images are embedded locally with [openai/clip-vit-base-patch32](https://huggingface.co/openai/clip-vit-base-patch32). 

* Slide texts and slide images are additionally embedded with [mistralai/Mistral-Multimodal-Embed-1B](https://huggingface.co/mistralai/Mistral-Multimodal-Embed-1B) ("Clipstral"). One model maps text and images into the same space; the text and image vectors are stored separately. Its model code is downloaded from Hugging Face (`trust_remote_code`), pinned to a reviewed revision (`REVISION` in `clipstral_embeddings.py`). Clipstral embeddings are computed after the CLIP image embeddings.

* Advanced Search generates editable slide outlines locally with the text-generation small language model [Qwen/Qwen3.5-0.8B](https://huggingface.co/Qwen/Qwen3.5-0.8B). The model is downloaded on first use.

The background worker stores vectors in `slidedesk.db`. 

Which embeddings are computed and used is configured per project with the gear
button right of the **Search** button. By default only Clipstral is enabled; the
other embeddings are off. Disabling an embedding keeps its cached vectors, so
re-enabling it does not recompute them. With `--no-scan`, newly enabled
embeddings are not computed.

Semantic search uses every enabled embedding that can match a text query
(Clipstral images and texts, slide texts, and AI slide descriptions; the CLIP
image embeddings are used for similar slides only) and merges their rankings.

“Show similar slides” presents one list from the enabled embeddings: AI slide
descriptions first, then visual matches, followed by additional text matches,
excluding duplicates. Any cache can supply results while the others are still
being built or unavailable.

## Similar and related projects

* [SlideFlow](https://github.com/michaelseliger/slideflow)
* [SlideInsight](https://github.com/NFDI4BIOIMAGE/SlideInsight)
* [pptx-automizer](https://github.com/singerla/pptx-automizer)

## Contributing

Contributions are welcome! Please feel free to submit a Pull Request. Note: Large parts of the code in this repository were vibe-coded using GitHub Copilot integration in Visual Studio Code. When modifying code here, consider using a similar tool.

## Acknowledgements

We acknowledge the financial support by the Federal Ministry of Research, Technology and Space of Germany and by Sächsische Staatsministerium für Wissenschaft, Kultur und Tourismus in the programme Center of Excellence for AI-research „Center for Scalable Data Analytics and Artificial Intelligence Dresden/Leipzig“, project identification number: ScaDS.AI

