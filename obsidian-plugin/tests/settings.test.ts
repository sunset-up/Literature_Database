import { describe, expect, it } from "vitest";
import {
  buildLaunchCandidates,
  DEFAULT_SETTINGS,
  loadSettings,
  settingsSchema,
  stableMarkerOptions,
} from "../src/settings";

describe("settings", () => {
  it("requires desktop paths and defaults the conda environment", () => {
    const settings = settingsSchema.parse({
      pythonExecutable: "C:/Miniconda/envs/literature_database/python.exe",
      cliExecutable: "literature-pipeline",
      zoteroDatabase: "C:/Users/me/Zotero/zotero.sqlite",
      zoteroDataDirectory: "C:/Users/me/Zotero",
      vaultOutputRoot: "文献库",
      markerOptionsJson: '{"output_format":"markdown"}',
      allowExternalImages: true,
      logLevel: "INFO",
      logMaxBytes: 5_242_880,
      logBackupCount: 3,
      logRetentionDays: 14,
    });
    expect(settings.condaEnvironment).toBe("literature_database");
    expect(settings.condaExecutable).toBe("conda");
  });

  it("restores every persisted field without losing Chinese or spaced paths", () => {
    const stored = {
      ...DEFAULT_SETTINGS,
      pythonExecutable: "C:/程序 文件/Python/python.exe",
      cliExecutable: "C:/我的 工具/literature-pipeline.exe",
      condaExecutable: "C:/Miniconda 三/condabin/conda.bat",
      condaEnvironment: "文献 环境",
      zoteroDatabase: "D:/资料 库/Zotero/zotero.sqlite",
      zoteroDataDirectory: "D:/资料 库/Zotero",
      vaultOutputRoot: "研究 笔记/文献库",
      markerOptionsJson: stableMarkerOptions('{"redo_inline_math":true,"output_format":"markdown"}'),
      allowExternalImages: true,
      logLevel: "DEBUG",
      logMaxBytes: 123456,
      logBackupCount: 7,
      logRetentionDays: 31,
    };
    expect(loadSettings(stored)).toEqual(stored);
  });

  it("serializes Marker options with stable keys and defaults", () => {
    expect(stableMarkerOptions('{"redo_inline_math":true,"output_format":"markdown"}')).toBe(
      '{"disable_image_extraction":false,"force_ocr":false,"output_format":"markdown","paginate_output":false,"redo_inline_math":true,"strip_existing_ocr":false}',
    );
  });

  it("builds direct, Python module, then conda argv without a shell", () => {
    const settings = loadSettings({
      ...DEFAULT_SETTINGS,
      cliExecutable: "C:/我的 工具/literature-pipeline.exe",
      pythonExecutable: "C:/程序 文件/python.exe",
      condaExecutable: "C:/Miniconda 三/conda.exe",
      condaEnvironment: "文献 环境",
    });
    expect(buildLaunchCandidates(settings, ["doctor"])).toEqual([
      { executable: settings.cliExecutable, args: ["doctor"], shell: false },
      { executable: settings.pythonExecutable, args: ["-m", "literature_pipeline", "doctor"], shell: false },
      { executable: settings.condaExecutable, args: ["run", "-n", "文献 环境", "python", "-m", "literature_pipeline", "doctor"], shell: false },
    ]);
  });
});
