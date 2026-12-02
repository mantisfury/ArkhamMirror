"""File decoder operations. Called only in a fresh worker process."""
import asyncio


def decode(operation, path, options):
    if operation == "classify":
        from arkham_shard_ingest.intake import IntakeManager

        intake = IntakeManager(path.parent, min_file_size=1, max_file_size_mb=100)
        intake._validate_file(path, path.suffix)
        info = intake.file_classifier.classify(path)
        return {key: getattr(info, key) for key in (
            "mime_type", "width", "height", "dpi", "page_count"
        )}

    if operation == "extract":
        from arkham_shard_ingest.workers.extract_worker import ExtractWorker

        result = asyncio.run(ExtractWorker().process_job("isolated", {
            "file_path": str(path), "file_type": options["kind"],
        }))
        if not result["success"]:
            raise ValueError
        return {key: result[key] for key in (
            "text", "pages", "page_texts", "document_metadata"
        ) if key in result}

    if operation == "ocr-page":
        from arkham_shard_ocr.tesseract import recognize

        return recognize(str(path), options["language"], detection_only=options["det_only"])

    if operation == "ocr-pdf":
        from arkham_shard_ocr.shard import OCRShard

        # No need to pass extracted text back to the worker. Recognize only
        # requested blank pages and let the caller reassemble the full result.
        native = None
        if options["count"] is not None:
            if not 0 < options["count"] <= 10000:
                raise ValueError
            native = ["skip"] * options["count"]
            for i in options["scans"]:
                native[i] = ""
        result = asyncio.run(OCRShard().ocr_pdf_file(
            str(path), "", "tesseract", options["language"], native_pages=native
        ))
        return {"pages": result["page_results"]}

    if operation == "exif":
        from arkham_shard_media_forensics.services.exif_extractor import ExifExtractor

        return asyncio.run(ExifExtractor(None).extract_all(path))

    if operation == "ela":
        from arkham_shard_media_forensics.services.ela_analyzer import ELAAnalyzer

        return asyncio.run(ELAAnalyzer(None).analyze(path, options["quality"], options["scale"]))

    if operation == "hashes":
        from arkham_shard_media_forensics.services.perceptual_hash import PerceptualHashService

        return asyncio.run(PerceptualHashService(None).compute_all_hashes(path))

    if operation == "provenance":
        from arkham_shard_provenance.forensics import MetadataForensicAnalyzer
        from pydantic import TypeAdapter

        analyzer = MetadataForensicAnalyzer()
        method = {
            "exif": analyzer.extract_exif,
            "pdf": analyzer.extract_pdf_metadata,
            "office": analyzer.extract_office_metadata,
        }[options["kind"]]
        result = method(str(path))
        return TypeAdapter(type(result)).dump_python(result, mode="json")

    if operation == "hidden":
        from dataclasses import asdict
        from arkham_shard_anomalies.hidden_content import HiddenContentDetector, HiddenContentConfig

        detector = HiddenContentDetector(HiddenContentConfig(**options.get("config", {})))
        if options["kind"] == "lsb":
            result = detector.analyze_lsb_image(str(path))
            if result is None:
                return {}
            return {**asdict(result), "is_suspicious": bool(result.is_suspicious)}
        if options["kind"] == "histogram":
            return detector.analyze_histogram(str(path)) or {}
        if options["kind"] == "mismatch":
            return {"result": detector.detect_file_type_mismatch(str(path), options["extension"])}

    if operation == "packet":
        from .packet_manifest import read_manifest

        return read_manifest(path.read_bytes())

    raise ValueError("Unsupported file operation")
