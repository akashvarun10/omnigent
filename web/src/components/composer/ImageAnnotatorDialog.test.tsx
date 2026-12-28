import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/host", () => ({ getEmbedRoot: () => null }));

import { ComposerAttachments } from "@/components/ComposerAttachments";
import { ImageLightboxProvider } from "@/components/ImageLightbox";
import {
  formatAnnotationsMarkdown,
  ImageAnnotatorDialog,
  renderAnnotatedImage,
  type ImageAnnotation,
} from "./ImageAnnotatorDialog";

const revoke = vi.fn();

beforeEach(() => {
  URL.createObjectURL = vi.fn(() => "blob:mock-image");
  URL.revokeObjectURL = revoke;
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  revoke.mockClear();
});

function makeImageFile(name = "screenshot.png"): File {
  return new File([new Uint8Array([137, 80, 78, 71])], name, { type: "image/png" });
}

function stubStageRect(element: HTMLElement) {
  vi.spyOn(element, "getBoundingClientRect").mockReturnValue({
    x: 0,
    y: 0,
    left: 0,
    top: 0,
    right: 400,
    bottom: 200,
    width: 400,
    height: 200,
    toJSON: () => ({}),
  });
}

describe("formatAnnotationsMarkdown", () => {
  it("returns empty string when no notes have content", () => {
    expect(formatAnnotationsMarkdown([])).toBe("");
    const blank: ImageAnnotation[] = [{ id: "1", mode: "pin", x: 0.2, y: 0.3, note: "   " }];
    expect(formatAnnotationsMarkdown(blank)).toBe("");
  });

  it("formats non-empty notes preserving their marker numbers", () => {
    const items: ImageAnnotation[] = [
      { id: "1", mode: "pin", x: 0.1, y: 0.2, note: "Align header button" },
      { id: "2", mode: "box", x: 0.3, y: 0.4, width: 0.2, height: 0.1, note: "" },
      { id: "3", mode: "pin", x: 0.5, y: 0.6, note: "  Fix padding  " },
    ];
    expect(formatAnnotationsMarkdown(items)).toBe(
      "Annotations:\n1. Align header button\n3. Fix padding",
    );
  });
});

describe("ImageAnnotatorDialog", () => {
  it("creates numbered pins on click, edits notes, and exports markdown on submit", async () => {
    const file = makeImageFile();
    const onSubmit = vi.fn();
    const onOpenChange = vi.fn();

    render(
      <ImageAnnotatorDialog
        open={true}
        onOpenChange={onOpenChange}
        file={file}
        onSubmit={onSubmit}
      />,
    );

    const stage = screen.getByTestId("image-annotator-stage");
    stubStageRect(stage);

    fireEvent.click(stage, { clientX: 80, clientY: 40 });
    fireEvent.click(stage, { clientX: 200, clientY: 120 });

    expect(screen.getByTestId("annotation-marker-1")).toHaveTextContent("1");
    expect(screen.getByTestId("annotation-marker-2")).toHaveTextContent("2");

    fireEvent.change(screen.getByTestId("annotation-note-1"), {
      target: { value: "Align header button" },
    });
    fireEvent.change(screen.getByTestId("annotation-note-2"), {
      target: { value: "Fix padding" },
    });

    fireEvent.click(screen.getByTestId("image-annotator-submit"));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledTimes(1);
    });

    expect(onSubmit).toHaveBeenCalledWith({
      // jsdom has no 2D canvas context, so the original File is returned gracefully.
      file,
      notesMarkdown: "Annotations:\n1. Align header button\n2. Fix padding",
    });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("supports box mode drag creation", () => {
    const file = makeImageFile();
    render(
      <ImageAnnotatorDialog open={true} onOpenChange={vi.fn()} file={file} onSubmit={vi.fn()} />,
    );

    const boxButton = screen.getByTestId("image-annotator-mode-box");
    fireEvent.click(boxButton);
    expect(boxButton).toHaveAttribute("aria-pressed", "true");

    const stage = screen.getByTestId("image-annotator-stage");
    stubStageRect(stage);

    fireEvent.pointerDown(stage, { clientX: 40, clientY: 20, pointerId: 1 });
    fireEvent.pointerMove(stage, { clientX: 160, clientY: 100, pointerId: 1 });
    fireEvent.pointerUp(stage, { clientX: 160, clientY: 100, pointerId: 1 });

    expect(screen.getByTestId("annotation-marker-1")).toHaveTextContent("1");
    expect(screen.getByTestId("annotation-note-1")).toBeInTheDocument();
  });

  it("deletes an annotation and renumbers remaining items", () => {
    const file = makeImageFile();
    render(
      <ImageAnnotatorDialog open={true} onOpenChange={vi.fn()} file={file} onSubmit={vi.fn()} />,
    );

    const stage = screen.getByTestId("image-annotator-stage");
    stubStageRect(stage);

    fireEvent.click(stage, { clientX: 50, clientY: 50 });
    fireEvent.click(stage, { clientX: 150, clientY: 50 });

    fireEvent.change(screen.getByTestId("annotation-note-1"), { target: { value: "First" } });
    fireEvent.change(screen.getByTestId("annotation-note-2"), { target: { value: "Second" } });

    fireEvent.click(screen.getByTestId("delete-annotation-1"));

    expect(screen.getByTestId("annotation-marker-1")).toHaveTextContent("1");
    expect(screen.queryByTestId("annotation-marker-2")).toBeNull();
    expect(screen.getByTestId("annotation-note-1")).toHaveValue("Second");
  });

  it("clears all annotations with the Clear all button", () => {
    const file = makeImageFile();
    render(
      <ImageAnnotatorDialog open={true} onOpenChange={vi.fn()} file={file} onSubmit={vi.fn()} />,
    );

    const clearButton = screen.getByTestId("image-annotator-clear");
    expect(clearButton).toBeDisabled();

    const stage = screen.getByTestId("image-annotator-stage");
    stubStageRect(stage);

    fireEvent.click(stage, { clientX: 50, clientY: 50 });
    fireEvent.click(stage, { clientX: 150, clientY: 50 });
    expect(clearButton).toBeEnabled();

    fireEvent.click(clearButton);

    expect(screen.queryByTestId("annotation-marker-1")).toBeNull();
    expect(clearButton).toBeDisabled();
  });

  it("opens from ComposerAttachments annotate button and calls onAnnotate", async () => {
    const file = makeImageFile("shot.png");
    const onAnnotate = vi.fn();

    render(
      <ImageLightboxProvider>
        <ComposerAttachments files={[file]} onRemove={vi.fn()} onAnnotate={onAnnotate} />
      </ImageLightboxProvider>,
    );

    fireEvent.click(screen.getByTestId("annotate-image-button"));

    const stage = screen.getByTestId("image-annotator-stage");
    stubStageRect(stage);
    fireEvent.click(stage, { clientX: 100, clientY: 80 });
    fireEvent.change(screen.getByTestId("annotation-note-1"), {
      target: { value: "Tighten spacing" },
    });

    fireEvent.click(screen.getByTestId("image-annotator-submit"));

    await waitFor(() => {
      expect(onAnnotate).toHaveBeenCalledWith(0, {
        file,
        notesMarkdown: "Annotations:\n1. Tighten spacing",
      });
    });
  });

  it("ignores non-primary mouse buttons when starting a box drag", () => {
    const file = makeImageFile();
    render(
      <ImageAnnotatorDialog open={true} onOpenChange={vi.fn()} file={file} onSubmit={vi.fn()} />,
    );

    fireEvent.click(screen.getByTestId("image-annotator-mode-box"));
    const stage = screen.getByTestId("image-annotator-stage");
    stubStageRect(stage);

    fireEvent.pointerDown(stage, { button: 2, clientX: 40, clientY: 20, pointerId: 1 });
    fireEvent.pointerMove(stage, { clientX: 160, clientY: 100, pointerId: 1 });
    fireEvent.pointerUp(stage, { clientX: 160, clientY: 100, pointerId: 1 });

    expect(screen.queryByTestId("annotation-marker-1")).toBeNull();
  });

  it("clears draft box on pointerCancel without creating an annotation", () => {
    const file = makeImageFile();
    render(
      <ImageAnnotatorDialog open={true} onOpenChange={vi.fn()} file={file} onSubmit={vi.fn()} />,
    );

    fireEvent.click(screen.getByTestId("image-annotator-mode-box"));
    const stage = screen.getByTestId("image-annotator-stage");
    stubStageRect(stage);

    fireEvent.pointerDown(stage, { button: 0, clientX: 40, clientY: 20, pointerId: 1 });
    fireEvent.pointerMove(stage, { clientX: 160, clientY: 100, pointerId: 1 });
    fireEvent.pointerCancel(stage, { pointerId: 1 });
    fireEvent.pointerUp(stage, { clientX: 160, clientY: 100, pointerId: 1 });

    expect(screen.queryByTestId("annotation-marker-1")).toBeNull();
  });
});

describe("renderAnnotatedImage", () => {
  it("replaces non-PNG extension with .png when re-encoding non-JPEG/WebP inputs", async () => {
    const fakeCtx = {
      drawImage: vi.fn(),
      save: vi.fn(),
      restore: vi.fn(),
      fillRect: vi.fn(),
      strokeRect: vi.fn(),
      beginPath: vi.fn(),
      arc: vi.fn(),
      fill: vi.fn(),
      stroke: vi.fn(),
      fillText: vi.fn(),
    };
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(
      fakeCtx as unknown as CanvasRenderingContext2D,
    );
    vi.spyOn(HTMLCanvasElement.prototype, "toBlob").mockImplementation((cb, type) => {
      cb(new Blob([new Uint8Array([1, 2, 3])], { type: type ?? "image/png" }));
    });
    const OrigImage = globalThis.Image;
    class MockImage {
      naturalWidth = 100;
      naturalHeight = 100;
      onload: (() => void) | null = null;
      onerror: (() => void) | null = null;
      set src(_value: string) {
        queueMicrotask(() => this.onload?.());
      }
    }
    vi.stubGlobal("Image", MockImage);

    try {
      const gifFile = new File([new Uint8Array([71, 73, 70])], "diagram.gif", {
        type: "image/gif",
      });
      const svgFile = new File([new Uint8Array([60, 115, 118, 103])], "icon.svg", {
        type: "image/svg+xml",
      });
      const pin: ImageAnnotation[] = [{ id: "1", mode: "pin", x: 0.5, y: 0.5, note: "Fix" }];

      const outGif = await renderAnnotatedImage(gifFile, pin);
      expect(outGif.type).toBe("image/png");
      expect(outGif.name).toBe("annotated-diagram.png");

      const outSvg = await renderAnnotatedImage(svgFile, pin);
      expect(outSvg.type).toBe("image/png");
      expect(outSvg.name).toBe("annotated-icon.png");
    } finally {
      vi.stubGlobal("Image", OrigImage);
    }
  });
});
