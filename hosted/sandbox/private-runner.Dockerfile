# Build with the matching FabricDicomCohortingToolkit checkout as the context.
FROM hls-runner-runtime:local
WORKDIR /app/FabricDicomCohortingToolkit
COPY --chown=hls:hls Deploy-DataAgent.ps1 deploy-notebook.ps1 materialize_reporting.py ./
COPY --chown=hls:hls ImagingReport.Report/ ./ImagingReport.Report/
COPY --chown=hls:hls ImagingReport.SemanticModel/ ./ImagingReport.SemanticModel/
COPY --chown=hls:hls dicom-viewer/Deploy-DicomViewer.ps1 dicom-viewer/ViewerNetwork.ps1 dicom-viewer/build_index.py ./dicom-viewer/
COPY --chown=hls:hls dicom-viewer/infra/*.bicep ./dicom-viewer/infra/
COPY --chown=hls:hls dicom-viewer/ohif/app-config.js dicom-viewer/ohif/staticwebapp.config.json ./dicom-viewer/ohif/
# The viewer generates its study index and OHIF build inside the target VNet.
COPY --chown=hls:hls dicom-viewer/proxy/app.py dicom-viewer/proxy/Dockerfile dicom-viewer/proxy/requirements.lock ./dicom-viewer/proxy/
WORKDIR /app/hls-data-accelerator/orchestrator
RUN python -c 'from activities import private_batch, private_reporting; import pyodbc'
CMD ["python", "-m", "activities.private_batch"]
