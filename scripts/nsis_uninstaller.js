"use strict";

// Loaded before electron-builder (see "build:win" in package.json).
//
// On macOS electron-builder cannot run the Windows installer to produce the
// uninstaller, so it copies the uninstaller out of a temporary installer. Its
// copy leaves out the icon patch NSIS applies to the program stub, while the
// checksum stored in the uninstaller covers the patched stub. Windows then
// refuses to run the uninstaller with "Installer integrity check has failed",
// which also stops every later installer from replacing the old version.
//
// This replaces that step with one that applies the patch and refuses to
// continue unless the checksum matches.

const fs = require("fs");
const zlib = require("zlib");
const { UninstallerReader } = require("app-builder-lib/out/targets/nsis/nsisUtil");

const SIGNATURE = Buffer.concat([Buffer.from([0xef, 0xbe, 0xad, 0xde]), Buffer.from("NullsoftInst")]);
const HEADER_SIZE = 28;
const NO_CHECKSUM_FLAG = 4;
// NSIS leaves the first 512 bytes of the file out of the checksum.
const UNCHECKED_BYTES = 512;

function isHeader(buffer, offset) {
  return buffer.length >= offset + HEADER_SIZE && buffer.subarray(offset + 4, offset + 20).equals(SIGNATURE);
}

function headerOffset(file) {
  for (let offset = 0; offset < file.length; offset += 512) {
    if (isHeader(file, offset)) {
      return offset;
    }
  }
  throw new Error("No NSIS header found in the temporary installer.");
}

function readBlocks(file, start) {
  const blocks = [];
  let position = start;
  while (position + 4 <= file.length) {
    const word = file.readUInt32LE(position);
    const size = word & 0x7fffffff;
    position += 4;
    if (size === 0 || position + size > file.length) {
      break;
    }
    const stored = file.subarray(position, position + size);
    blocks.push(word & 0x80000000 ? zlib.inflateRawSync(stored) : stored);
    position += size;
  }
  return blocks;
}

// The patch is a list of (size, offset, bytes) entries ended by a zero size.
function patchIcons(stub, patch) {
  const patched = Buffer.from(stub);
  let position = 0;
  while (position + 4 <= patch.length) {
    const size = patch.readUInt32LE(position);
    if (size === 0) {
      return patched;
    }
    if (position + 8 > patch.length) {
      return null;
    }
    const offset = patch.readUInt32LE(position + 4);
    const start = position + 8;
    if (start + size > patch.length || offset + size > stub.length) {
      return null;
    }
    patch.copy(patched, offset, start, start + size);
    position = start + size;
  }
  return null;
}

function checksumMatches(stub, data) {
  const end = data.length - 4;
  const actual = zlib.crc32(data.subarray(0, end), zlib.crc32(stub.subarray(UNCHECKED_BYTES)));
  return actual === data.readUInt32LE(end);
}

async function writeUninstaller(installerPath, uninstallerPath) {
  const file = await fs.promises.readFile(installerPath);
  const offset = headerOffset(file);
  const stub = file.subarray(0, offset);
  const blocks = readBlocks(file, offset + HEADER_SIZE);
  // Block 0 is the installer's own header; the uninstaller starts with a header of its own.
  const index = blocks.findIndex((block, position) => position > 0 && isHeader(block, 0));
  if (index < 0) {
    throw new Error("No uninstaller found in the temporary installer.");
  }
  const data = blocks[index];
  // NSIS stores the icon patch in the block just before the uninstaller.
  const patched = index > 1 ? patchIcons(stub, blocks[index - 1]) : null;
  const candidates = patched ? [patched, stub] : [stub];
  const hasChecksum = (data.readUInt32LE(0) & NO_CHECKSUM_FLAG) === 0;
  const usable = hasChecksum ? candidates.find((candidate) => checksumMatches(candidate, data)) : candidates[0];
  if (!usable) {
    throw new Error("The uninstaller checksum does not match, so Windows would refuse to run it.");
  }
  await fs.promises.writeFile(uninstallerPath, Buffer.concat([usable, data]));
}

UninstallerReader.exec = writeUninstaller;
