Name:           manager-dashboard-compose
Version:        %{delivery_version}
Release:        %{delivery_release}
Summary:        Compose deployment files for Manager Dashboard
License:        LicenseRef-Unspecified
BuildArch:      noarch
Source0:        manager-dashboard-payload.tar

# The payload is a container build context, not host executables.
AutoReqProv:    no
%global __os_install_post %{nil}

%description
Compose configuration, application sources, migrations and operations guide.
The service is configured and started separately under its service account.

%install
mkdir -p %{buildroot}%{_datadir}/manager-dashboard
tar -xf %{SOURCE0} -C %{buildroot}%{_datadir}/manager-dashboard

%files
%{_datadir}/manager-dashboard
