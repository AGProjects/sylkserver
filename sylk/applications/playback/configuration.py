
import os

from application.configuration import ConfigFile, ConfigSection, ConfigSetting

from sylk.configuration import ServerConfig
from sylk.configuration.datatypes import Path
from sylk.resources import Resources

__all__ = 'get_config', 'GeneralConfig'


class GeneralConfig(ConfigSection):
    __cfgfile__ = 'playback.ini'
    __section__ = 'Playback'

    files_dir = ConfigSetting(type=Path, value=Path(Resources.get('sounds')))
    enable_video = False
    answer_delay = 1
    timeout = 60
    enable_chuck_norris_reply = True
    stereo = False
    random_index = False
    rtp_statistics_enabled = False
    rtp_statistics_log = ConfigSetting(type=Path, value=Path(os.path.join(ServerConfig.log_dir.normalized, 'playback', 'rtp.log')))
    rtp_statistics_interval = 5


class PlaybackConfig(ConfigSection):
    __cfgfile__ = 'playback.ini'

    file = ConfigSetting(type=Path, value=None)
    directory = ConfigSetting(type=Path, value=None)    # a folder: each call plays one of its files at random
    enable_video = GeneralConfig.enable_video
    answer_delay = GeneralConfig.answer_delay
    timeout = GeneralConfig.timeout
    enable_chuck_norris_reply = GeneralConfig.enable_chuck_norris_reply
    stereo = GeneralConfig.stereo
    random_index = GeneralConfig.random_index


class Configuration(object):
    def __init__(self, data):
        self.__dict__.update(data)


def get_config(uri):
    config_file = ConfigFile(PlaybackConfig.__cfgfile__)
    GeneralConfig.read(cfgfile=config_file)
    section = config_file.get_section(uri)
    if section is not None:
        PlaybackConfig.read(section=uri)
        # file or directory, not both (config.error: the call is rejected); neither: the session plays silence
        if PlaybackConfig.file is not None and not os.path.isabs(PlaybackConfig.file):
            PlaybackConfig.file = os.path.join(GeneralConfig.files_dir, PlaybackConfig.file)
        if PlaybackConfig.directory is not None and not os.path.isabs(PlaybackConfig.directory):
            PlaybackConfig.directory = os.path.join(GeneralConfig.files_dir, PlaybackConfig.directory)
        config = Configuration(dict(PlaybackConfig))
        config.error = None
        if config.file is not None and config.directory is not None:
            config.error = 'both file and directory are set (one of them only)'
        elif config.directory is not None:     # the folder is what plays (the rest of the code takes a folder in file)
            config.file = config.directory
        PlaybackConfig.reset()
        return config
    return None
