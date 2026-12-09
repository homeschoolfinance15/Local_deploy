from pydantic import BaseModel, Field


class ComponentArtifact(BaseModel):
    version: str
    url: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ReleaseManifest(BaseModel):
    """Signed by CI; verified by box-manager before anything is installed (SPEC §11.2).

    ``components`` maps component name ("box-manager", "boxd", "ollama") to a platform-key
    map. boxd / box-manager use ``{os}-{arch}``; ollama uses ``{os}-{arch}-{accel}``.
    """

    release: str
    components: dict[str, dict[str, ComponentArtifact]]
    catalog: str
    min_protocol: int = 1
    notes: str = ""

    def artifact(self, component: str, platform_key: str) -> ComponentArtifact | None:
        return self.components.get(component, {}).get(platform_key)
