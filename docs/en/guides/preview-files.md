# Look at files

English · [中文](../../zh/guides/preview-files.md)

Pictures, documents and web pages your agents make open in Studio; there is no branch to fetch. There are three ways in:

- **Conversation**: **Files** on a run's card lists what the run added and changed. File and task names in the Brain's replies open too: a merged file opens as it is on the integration branch, any other as its task handed it in.
- **Task details**: open a file in the changes and click **Preview**. A changed picture is shown before and after, side by side; for other files you switch between the two.
- **Project files**: the folder icon above the conversation list. It shows the integration branch, or the main branch if you switch. Read only.

You see files that are committed to git.

| Type | Limit |
| --- | --- |
| Pictures (PNG, JPG, GIF, WebP, AVIF, BMP, ICO, SVG) | 50 MB |
| PDF | 100 MB |
| Markdown, plain text | 2 MB, 1 MB |
| Web pages (HTML) | 5 MB |
| Audio, video | 500 MB, 2 GB |
| Word, Excel, PowerPoint (needs installing, see below) | 50 MB |

Other types and larger files can be downloaded, both the version before and the one after. Which audio and video formats play depends on your browser.

## Web pages

Agents write these pages, so they open in an isolated frame that cannot read your Studio sign-in or act in Studio. By default scripts run and the network is off. You can turn scripts off, or allow https sites; the choice lasts for that one preview. Project files a page refers to are included; files its scripts load later are not.

## Office documents

In Build mode, open **Integrations** in the left panel and click **Install** on **Office document preview**. BrainSwat downloads about 203 MB from LibreOffice's official site into the data directory, where it takes about 750 MB. No administrator password is needed. System libraries and a Chinese font, if missing, come from the system's own apt sources and also stay in the data directory. It is put into use only after a test document converts.

Files are converted to PDF on the Broker's machine and are not uploaded. Macros and outside links in a document do nothing. The first opening takes a few seconds; after that it is immediate. Spreadsheets appear as printed pages, and the layout may differ slightly from Office.

The one-click install works on Linux and WSL (x86_64 and ARM64, glibc 2.28 or newer). On a distribution without apt, first install the libraries the message names. On macOS and Windows, install LibreOffice yourself, then click **Find and check**. Those two systems and ARM64 have not been tested yet.
