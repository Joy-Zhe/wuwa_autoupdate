# WuWa 自动更新

自动同步 Steam `appmanifest_*.acf`，使用国服文件启动Steam WuWa，并解决Steam WuWa更新问题。

同步内容：

- `StateFlags = 4`
- `buildid`
- `TargetBuildID`
- `InstalledDepots.<depot_id>.manifest`
- `InstalledDepots.<depot_id>.size`
- `LaunchOptions`

## 配置

示例见 [targets.json](./targets.json)。

常用字段：

- `steam_root`：Steam 安装目录
- `acf_path`：Steam Library 中 `appmanifest_*.acf` 的路径
- `game_root`：WuWa根目录

示例：

```json
{
  "steam_root": "C:\\Program Files (x86)\\Steam",
  "log_dir": "logs",
  "backup_dir": "backups",
  "targets": [
    {
      "name": "wuwa",
      "app_id": 3513350,
      "acf_path": "H:\\SteamLibrary\\steamapps\\appmanifest_3513350.acf",
      "game_root": "E:\\Games\\Wuthering Waves",
      "launch_options": "\"{game_root}\\Wuthering Waves Game\\Wuthering Waves.exe\" %command%",
      "depot_ids": [3513351]
    }
  ]
}
```

## 用法

> 首次运行需要关闭Steam客户端，并确保安装了conda

创建环境：

```powershell
.\setup_conda_env.ps1
```

手动同步/首次创建：

```powershell
conda run -n wuwa-autoupdate python .\update_acf.py --config .\targets.json --verbose
```

预览改动：

```powershell
conda run -n wuwa-autoupdate python .\update_acf.py --config .\targets.json --dry-run --verbose
```

注册开机自启：

```powershell
.\register_startup_task.ps1
```

移除开机自启：

```powershell
.\unregister_startup_task.ps1
```
