# Using ArkhamMirror offline

The [private Docker setup](local-network.md) blocks outgoing connections from the app by default. Keyword search and English Tesseract OCR need no extra models. Semantic search compares the meaning of passages using a separate embedding model. It works offline only when compatible weights are installed and the documents are indexed with that model. A language model server on the host is unreachable in this setup.

## Prepare the installation

For a computer that stays disconnected, build on a trusted, connected computer with the same processor architecture and Linux containers. Use a clean copy of the exact revision you plan to install. Follow the [local setup steps](local-network.md#start-a-private-installation) through the build step and then save the two images.

```sh
docker image save -o arkham-images.tar shattered:local shattered-postgres:local
```

Transfer the images and a clean copy of that same source revision, including the Compose files, scripts, configuration and migrations. Keep the build computer's credentials, `.env`, database and uploads off the transfer media. Record the archive's SHA-256 checksum separately and check it after transfer.

On the disconnected computer, use a local Docker Engine 28 or newer with the Compose plugin. Load the images. For a **new installation only**, generate fresh settings. If upgrading, keep the old credentials and follow the [backup and upgrade guide](../STARTUP.md#upgrading-existing-docker-installations).

```sh
docker image load -i arkham-images.tar
python scripts/configure_local.py
python scripts/local.py up
python scripts/local.py status
```

Complete first-time account setup as described in the [local guide](local-network.md#start-a-private-installation). The launcher starts the prebuilt images without pulling new ones. Leave provider mode off.

## Optional embedding model

The app uses a separate Docker volume named `shattered_model_cache`. Private mode mounts it read-only. The file worker, database and browser relay have no access to it. The volume survives app recreation. Provider mode makes the cache writable and allows general outgoing connections. It is unnecessary for importing a model you already have.

**Use only a trusted, reviewed model and revision.** Model files are loaded by the app, outside the document worker. The following procedure assumes a complete, vetted Hugging Face Hub cache for the default `sentence-transformers/all-MiniLM-L6-v2` model. Include the Safetensors weights, tokenizer, Sentence Transformers and pooling settings. Keep the `refs/main`, `snapshots` and `blobs` layout intact. Check that any symbolic links resolve within the model folder. Exclude executable code, pickle weights, tokens and unrelated models. If you cannot establish the model's source and integrity, use keyword search.

1. In the trusted cache's `hub` directory, archive just the model folder. Record the approved revision and archive checksum. Transfer the archive and verify its checksum.

   ```sh
   tar -cf minilm.tar models--sentence-transformers--all-MiniLM-L6-v2
   ```

2. On the destination, stop the app with `python scripts/local.py stop`. Run the import below from the folder containing the archive. Use a Unix shell or Windows Command Prompt for the input redirection. The temporary container has no network, host directory mounts, provider keys or case files. It writes as the app user to the model volume. This is a first import and it refuses to overwrite existing files.

   ```sh
   docker run --rm -i --pull never --network none --read-only --cap-drop ALL --mount type=volume,source=shattered_model_cache,target=/app/embedding_cache --entrypoint tar shattered:local -xf - -C /app/embedding_cache --keep-old-files < minilm.tar
   ```

3. In the repository folder, confirm `.env` uses the default `EMBED_MODEL` or leaves it unset. Start private mode and verify the installed model can turn a test phrase into a vector with 384 numbers.

   ```sh
   python scripts/local.py up
   docker compose -f docker-compose.yml exec app python -c "from arkham_shard_embed.embedder import EmbedConfig, EmbeddingManager; print(len(EmbeddingManager(EmbedConfig(model='all-MiniLM-L6-v2', device='cpu')).embed_text('sample text')))"
   ```

4. Test semantic search on a small, non-sensitive indexed document. If loading fails, check the cache layout, file permissions and approved revision. Changing the embedding model requires rebuilding the document vectors. Hybrid search may fall back to keywords.

The automated offline check uses a tiny locally generated model. It verifies that a fresh container can load cached weights and calculate embeddings without a network. It does not validate the safety, completeness or search quality of imported models.

## Backups and updates

Back up the database, document volume and private configuration together. Preserve approved model archives and their checksums separately so you can restore the exact model. Updating the images requires another trusted transfer. The container settings cannot isolate the rest of the computer, your browser, removable media or backups.
