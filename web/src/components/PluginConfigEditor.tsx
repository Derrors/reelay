import { PLUGIN_UI } from '@/plugins';
import type { PluginConfigProps } from '@/plugins/types';
import type { IExtension } from '@/lib/types';
import { at, type Obj } from '@/lib/values';

/** 插件的专用设置编辑器（按 config_type 查 plugins/ 里的组件）；编辑器只读写 plugins.<插件名> 这一段。 */
export default function PluginConfigEditor({ extension, config, saved, setConfig }: { extension: IExtension } & PluginConfigProps) {
  const Editor = extension.config_type ? PLUGIN_UI[extension.config_type]?.editor : undefined;
  if (!Editor) return null;
  const section = at(at(config, 'plugins'), extension.name);
  const savedSection = saved ? at(at(saved, 'plugins'), extension.name) : undefined;
  const setSection = (update: (section: Obj) => Obj) => setConfig(c => {
    const plugins = at(c, 'plugins');
    return { ...c, plugins: { ...plugins, [extension.name]: update(at(plugins, extension.name)) } };
  });
  return <Editor section={section} setSection={setSection} savedSection={savedSection} />;
}
